# -*- coding: utf-8 -*-
"""第 3 轮自测（一）：汇率牌价与跨境结算、提现风控、银行水单对账（指定单号 / 自动凑单 / 乱序补偿 / 原子性）、退汇冲正。"""
from __future__ import annotations

from selftests.fixtures import ZERO_SPLITS, World
from selftests.harness import ServerTestCase, balance, explain

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]


def pools_of(body: dict) -> tuple[str, ...]:
    """账户七个数字：(pending, settled, frozen, debt, withdrawn, pending_withdrawal, available)。"""
    return (body["pending_balance"], body["settled_balance"], body["frozen_balance"], body["debt_balance"],
            body["withdrawn_total"], body["pending_withdrawal"], body["available_balance"])


class TreasuryTestCase(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_TY", tiers=ONE_TIER)

    def funded(self, order_id: str = "O_FUND") -> dict:
        """完单并释放一单：商家已入账 87.36。"""
        self.expect(200, *self.w.create(order_id))
        self.expect(200, *self.w.complete(order_id))
        self.expect(200, *self.w.release(f"REL_{order_id}", "2026-01-10T00:00:00Z"))
        return balance(self.c, self.w.merchant)

    def merchant_pools(self) -> tuple[str, ...]:
        return pools_of(balance(self.c, self.w.merchant))


class FxTest(TreasuryTestCase):
    def test_upsert_and_quote(self):
        w = self.w
        up = self.expect(200, *w.fx("EUR", "USD", "1.1000", 50, "2026-01-01"))
        self.assertEqual(up, {"ok": True, "base_currency": "EUR", "quote_currency": "USD",
                             "effective_date": "2026-01-01", "duplicate": False})
        self.assertTrue(self.expect(200, *w.fx("EUR", "USD", "1.1000", 50, "2026-01-01"))["duplicate"])
        self.expect(409, *w.fx("EUR", "USD", "1.2000", 50, "2026-01-01"))           # 同一生效日内容不同
        quote = self.expect(200, *w.fx_quote("EUR", "USD", "2026-01-15"))
        self.assertEqual(quote, {
            "ok": True, "base_currency": "EUR", "quote_currency": "USD", "effective_date": "2026-01-01",
            "rate": "1.1000", "spread_bps": 50, "effective_rate_after_spread": "1.0945",
        })
        # 新牌价只在生效日期之后被取到；as_of 早于其知晓时间时仍返回旧牌价
        self.expect(200, *w.fx("EUR", "USD", "1.2000", 100, "2026-02-01", recorded_at="2026-02-01T00:00:00Z"))
        self.assertEqual(self.expect(200, *w.fx_quote("EUR", "USD", "2026-01-15"))["rate"], "1.1000")
        later = self.expect(200, *w.fx_quote("EUR", "USD", "2026-02-15"))
        self.assertEqual((later["effective_date"], later["rate"], later["spread_bps"], later["effective_rate_after_spread"]),
                         ("2026-02-01", "1.2000", 100, "1.1880"))
        self.assertEqual(self.expect(200, *w.fx_quote("EUR", "USD", "2026-02-15", as_of="2026-01-31T00:00:00Z"))["rate"],
                         "1.1000")
        self.expect(404, *w.fx_quote("EUR", "GBP", "2026-01-15"))                    # 异币种未配置牌价
        same = self.expect(200, *w.fx_quote("EUR", "EUR", "2026-01-15"))
        self.assertEqual((same["rate"], same["spread_bps"], same["effective_rate_after_spread"]), ("1.0000", 0, "1.0000"))
        self.expect(400, *w.fx("EUR", "EUR"))
        self.expect(400, *w.fx("EUR", "USD", "-1"))
        self.expect(400, *w.fx("EUR", "USD", "1.1", 10000))
        self.expect(400, *w.fx("EUR", "USD", "1.1", 50, "2026-13-01"))
        self.expect(400, *self.c.get("/api/v1/fx-rates/quote?base=EUR&quote=USD"))

    def test_cross_border_order_locks_mid_rate_and_refund_inherits_it(self):
        w = self.w                                                                # 结算币种 EUR
        self.expect(200, *w.fx("EUR", "USD", "1.1000", 50, "2026-01-01"))
        lines = [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": "100.00", "qty": 1}]
        self.expect(200, *w.create("O_X", lines=lines, fee="5.00", base="5.00", distance="1.00",
                                   order_currency="USD", customer_paid="105.00"))
        # 只配置了 EUR→USD：USD 金额折算到 EUR 取其倒数（1 / 1.1000，保留 10 位小数）
        self.assertEqual((explain(self.c, "O_X")["fx_rate_used"], explain(self.c, "O_X")["settlement_currency"]),
                         ("0.9090909091", "EUR"))
        cmp = self.expect(200, *w.complete("O_X"))
        # 牌价方向是 1 EUR = 1.1000 USD：USD 金额折算到 EUR 按 1 / 1.1（不扣点差），逐项取整
        # 商品 100.00 USD → 90.91 EUR（净 84.96 + 税 5.95）；运费 5.00 → 4.55；顾客实付取分项之和 95.46
        self.assertEqual(cmp["splits"], {
            "customer_paid": "95.46", "merchant_net": "66.27", "platform_net": "13.92",
            "agent_net": "3.40", "rider_net": "5.92", "tax_amount": "5.95",
        })
        # 退款未单独指定汇率：沿用原单锁定的折算率（100.00 + 5.00 USD 退满 → 五方精确归零）
        self.expect(200, *w.refund("O_X", "R_X", "ORDER_ABORTED", items="100.00", delivery="5.00", total="105.00"))
        self.assertEqual(explain(self.c, "O_X")["net_splits"], ZERO_SPLITS)
        status, body = w.create("O_GBP", lines=lines, fee="5.00", base="5.00", distance="1.00",
                                order_currency="GBP", customer_paid="105.00")
        self.assertEqual((status, body["error"]), (400, "FX_RATE_NOT_FOUND"))        # 无可用汇率拒绝建单

    def test_withdrawal_converts_with_spread_and_moves_principal(self):
        w = self.w
        self.expect(200, *w.fx("EUR", "USD", "1.1000", 50, "2026-01-01"))
        self.funded()
        wd = self.expect(200, *w.withdraw("WD_1", "50.00", payout="USD"))
        # 50.00 × 1.1000 × (1 − 50/10000) = 54.725 → 54.73
        self.assertEqual(wd, {"ok": True, "withdrawal_id": "WD_1", "duplicate": False, "status": "PENDING",
                              "amount": "50.00", "currency": "EUR", "payout_currency": "USD", "payout_amount": "54.73"})
        self.assertEqual(self.merchant_pools(), ("0.00", "37.36", "0.00", "0.00", "0.00", "50.00", "37.36"))
        same_ccy = self.expect(200, *w.withdraw("WD_2", "37.36"))                  # 同币种不扣点差
        self.assertEqual((same_ccy["payout_currency"], same_ccy["payout_amount"]), ("EUR", "37.36"))
        status, body = w.withdraw("WD_3", "1.00")
        self.assertEqual((status, body["error"]), (409, "INSUFFICIENT_AVAILABLE"))
        self.expect(400, *w.withdraw("WD_4", "0"))
        self.expect(400, *w.withdraw("WD_4", "-1"))
        self.assertTrue(self.expect(200, *w.withdraw("WD_1", "50.00", payout="USD"))["duplicate"])
        self.expect(409, *w.withdraw("WD_1", "10.00", payout="USD"))
        self.assertEqual(self.merchant_pools()[5], "87.36")                        # 重放没有多冻结一分钱

    def test_missing_rate_and_outstanding_debt_block_withdrawal(self):
        w = self.w
        self.funded()
        status, body = w.withdraw("WD_G", "10.00", payout="GBP")
        self.assertEqual((status, body["error"]), (400, "FX_RATE_NOT_FOUND"))
        charge = self.expect(200, *w.vas("V_DEBT", amount="100.00"))              # 119.00 − 87.36 → 欠款 31.64
        self.assertEqual(charge["debt_incurred"], "31.64")
        status, body = w.withdraw("WD_D", "1.00")
        self.assertEqual((status, body["error"]), (409, "DEBT_OUTSTANDING"))


class ReconciliationTest(TreasuryTestCase):
    def bank_line(self, txn: str, paid: str, fee: str = "0.00", **extra) -> dict:
        return self.w.bank_line(txn, paid, fee, entity=extra.pop("entity", self.w.merchant), **extra)

    def test_explicit_ids_match_mismatch_and_replay(self):
        w = self.w
        self.funded()
        self.expect(200, *w.withdraw("WD_A", "20.00", at="2026-01-16T10:00:00Z"))
        self.expect(200, *w.withdraw("WD_B", "10.00", at="2026-01-16T11:00:00Z"))
        batch = self.expect(200, *w.bank_statements([self.bank_line("BT_1", "19.00", "1.00", withdrawal_ids=["WD_A"]),
                                               self.bank_line("BT_2", "9.50", withdrawal_ids=["WD_B"])]))
        # 银行划扣总额 = paid_amount + bank_fee：19 + 1 = 20.00 命中；9.50 ≠ 10.00 对不上
        self.assertEqual(batch, {"ok": True, "batch_id": "BAT_1", "duplicate": False, "results": [
            {"bank_txn_id": "BT_1", "status": "MATCHED", "matched_withdrawal_ids": ["WD_A"]},
            {"bank_txn_id": "BT_2", "status": "MISMATCH", "matched_withdrawal_ids": []},
        ]})
        self.assertEqual(self.merchant_pools()[1::], ("57.36", "0.00", "0.00", "20.00", "10.00", "57.36"))
        replay = self.expect(200, *w.bank_statements([self.bank_line("BT_1", "19.00", "1.00", withdrawal_ids=["WD_A"])], batch_id="BAT_2"))
        self.assertEqual(replay["results"][0]["status"], "MATCHED")
        self.assertEqual(self.merchant_pools()[4], "20.00")                        # 同一银行流水号只核销一次
        self.expect(409, *w.bank_statements([self.bank_line("BT_1", "18.00", "1.00", withdrawal_ids=["WD_A"])]))
        # 多单合并核销：一张水单对应多张提现单
        self.expect(200, *w.bank_statements([self.bank_line("BT_3", "10.00", withdrawal_ids=["WD_B"])]))
        snap = self.expect(200, *w.audit())
        self.assertEqual([(item["bank_txn_id"], item["status"]) for item in snap["bank_statements"]],
                         [("BT_1", "MATCHED"), ("BT_2", "MISMATCH"), ("BT_3", "MATCHED")])
        self.assertEqual({(item["withdrawal_id"], item["status"]) for item in snap["withdrawals"]},
                         {("WD_A", "RECONCILED"), ("WD_B", "RECONCILED")})

    def test_statement_arriving_before_withdrawal_is_staged_then_auto_reconciled(self):
        w = self.w
        self.funded()
        early = self.expect(200, *w.bank_statements([self.bank_line("BT_E", "5.00", withdrawal_ids=["WD_Z"])]))
        self.assertEqual(early["results"][0]["status"], "UNMATCHED")              # 提现单还没到：进乱序待补偿池
        snap = self.expect(200, *w.audit())
        self.assertEqual([(item["kind"], item["bank_txn_id"]) for item in snap["pending_out_of_order"]],
                         [("BANK_STATEMENT", "BT_E")])
        wd = self.expect(200, *w.withdraw("WD_Z", "5.00"))                       # 提现单一到自动触发对账
        self.assertEqual(wd["status"], "RECONCILED")
        snap = self.expect(200, *w.audit())
        self.assertEqual((snap["pending_out_of_order"], snap["bank_statements"][0]["status"]), ([], "MATCHED"))
        self.assertEqual(self.merchant_pools()[1::], ("82.36", "0.00", "0.00", "5.00", "0.00", "82.36"))

    def test_auto_subset_matching_is_deterministic_and_retries_on_new_withdrawals(self):
        w = self.w
        self.funded()
        for index, amount in enumerate(("10.00", "20.00", "12.36")):
            self.expect(200, *w.withdraw(f"WD_{index + 1}", amount, at=f"2026-01-16T1{index}:00:00Z"))
        self.assertEqual(self.expect(200, *w.bank_statements([self.bank_line("BT_25", "25.00")]))["results"][0]["status"],
                         "UNMATCHED")                                             # 10 / 20 / 12.36 凑不出 25.00
        # 新提现单 5.00 到达：20.00 + 5.00 = 25.00 → 乱序水单被自动配平
        self.assertEqual(self.expect(200, *w.withdraw("WD_4", "5.00", at="2026-01-16T14:00:00Z"))["status"], "RECONCILED")
        # 在途只剩 10.00 与 12.36 → 凑不出 30.00，继续留在待补偿池
        unmatched = self.expect(200, *w.bank_statements([self.bank_line("BT_30", "30.00")]))["results"][0]
        self.assertEqual((unmatched["status"], unmatched["matched_withdrawal_ids"]), ("UNMATCHED", []))
        # 再来一张 7.64：10.00 + 12.36 + 7.64 = 30.00
        self.assertEqual(self.expect(200, *w.withdraw("WD_5", "7.64", at="2026-01-16T15:00:00Z"))["status"], "RECONCILED")
        self.assertEqual(self.merchant_pools()[1::], ("32.36", "0.00", "0.00", "55.00", "0.00", "32.36"))

    def test_atomic_batch_rolls_back_and_non_atomic_reports_invalid_rows(self):
        w = self.w
        self.funded()
        self.expect(200, *w.withdraw("WD_X", "10.00"))
        valid = self.bank_line("BT_OK", "10.00", withdrawal_ids=["WD_X"])
        invalid = self.bank_line("BT_BAD", "-1.00")
        status, body = w.bank_statements([valid, invalid], batch_id="BAT_ATOMIC")
        self.assertEqual((status, body["error"]), (400, "INVALID_STATEMENT"))
        self.assertEqual(self.merchant_pools()[5], "10.00")                       # 整批回滚：合法那条也没核销
        snap = self.expect(200, *w.audit())
        self.assertEqual(snap["bank_statements"], [])
        relaxed = self.expect(200, *w.bank_statements([valid, invalid], batch_id="BAT_LENIENT", atomic=False))
        self.assertEqual([(item["bank_txn_id"], item["status"]) for item in relaxed["results"]],
                         [("BT_OK", "MATCHED"), ("BT_BAD", "UNMATCHED")])
        self.assertIn("error", relaxed["results"][1])
        self.assertEqual(self.merchant_pools()[4], "10.00")

    def test_bank_return_refunds_principal_and_books_return_fee(self):
        w = self.w
        self.funded()
        self.expect(200, *w.withdraw("WD_P", "20.00"))
        self.expect(200, *w.withdraw("WD_R", "30.00", at="2026-01-16T11:00:00Z"))
        self.expect(200, *w.bank_statements([self.bank_line("BT_R", "30.00", withdrawal_ids=["WD_R"])]))   # WD_R 已核销
        self.assertEqual(self.merchant_pools()[1::], ("37.36", "0.00", "0.00", "30.00", "20.00", "37.36"))

        returned = self.expect(200, *w.bank_return("RET_1", "WD_P", "5.00"))     # 在途提现被退票
        self.assertEqual(returned, {"ok": True, "return_id": "RET_1", "withdrawal_id": "WD_P", "status": "RETURNED",
                                   "return_fee": "5.00", "duplicate": False})
        self.assertEqual(self.merchant_pools()[1::], ("52.36", "0.00", "0.00", "30.00", "0.00", "52.36"))
        fee_entries = [entry for entry in self.c.get(f"/api/v1/orgs/{w.merchant}/ledger")[1]["entries"]
                       if entry["entry_type"] == "BANK_RETURN_FEE"]
        self.assertEqual([(entry["merchant_delta"], entry["customer_cash_delta"], entry["entry_type"]) for entry in fee_entries],
                         [("-5.00", "-5.00", "BANK_RETURN_FEE")])

        self.expect(200, *w.bank_return("RET_2", "WD_R", "0.00"))                # 已核销提现被退票：冲减已提现
        self.assertEqual(self.merchant_pools()[1::], ("82.36", "0.00", "0.00", "0.00", "0.00", "82.36"))
        status, body = w.bank_return("RET_3", "WD_P", "1.00")
        self.assertEqual((status, body["error"]), (409, "WITHDRAWAL_ALREADY_RETURNED"))
        self.expect(404, *w.bank_return("RET_4", "WD_NOPE", "1.00"))
        self.assertTrue(self.expect(200, *w.bank_return("RET_1", "WD_P", "5.00"))["duplicate"])
        self.assertEqual(self.merchant_pools()[1], "82.36")

    def test_returned_principal_offsets_debt_and_fee_shortfall_becomes_debt(self):
        w = self.w
        self.funded()
        self.expect(200, *w.withdraw("WD_D", "10.00"))
        self.expect(200, *w.vas("V_BIG", amount="200.00"))                       # 238.00 − 77.36 → 欠款 160.64
        self.assertEqual(self.merchant_pools()[2:4], ("0.00", "160.64"))
        self.expect(200, *w.bank_return("RET_D", "WD_D", "5.00"))
        # 本金 10.00 先抵欠款 → 欠款 150.64；退汇费 5.00 无可扣 → 欠款 155.64
        self.assertEqual(self.merchant_pools()[1:4], ("0.00", "0.00", "155.64"))
        self.assertEqual(self.merchant_pools()[5], "0.00")

    def test_treasury_chain_leaves_the_ledger_closable(self):
        """提现、核销、两笔退汇走完一轮：各资金池与分录仍对得上（净额 = 已入账 − 退汇费），会计期间照常可关。"""
        w = self.w
        self.funded()
        self.expect(200, *w.withdraw("WD_A", "20.00"))
        self.expect(200, *w.withdraw("WD_B", "30.00", at="2026-01-16T11:00:00Z"))
        self.expect(200, *w.bank_statements([self.bank_line("BT_B", "30.00", withdrawal_ids=["WD_B"])]))
        self.expect(200, *w.bank_return("RET_A", "WD_A", "5.00"))
        self.expect(200, *w.bank_return("RET_B", "WD_B", "5.00"))
        self.assertEqual(self.merchant_pools(), ("0.00", "77.36", "0.00", "0.00", "0.00", "0.00", "77.36"))
        closed = self.expect(200, *w.close_period("2026-01"))
        self.assertEqual(closed["entry_count"], 3)                                 # 结算 1 条 + 退汇手续费 2 条
        status, periods = w.period_status()
        self.assertEqual([(item["period"], item["entry_count"], item["closed"]) for item in periods["periods"]],
                         [("2026-01", 3, True)])
