# -*- coding: utf-8 -*-
"""第 3 轮自测（二）：会计期间关账与跨期路由、门店过户两种交割模式、年度返点与累进佣金重算、审计快照。"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from selftests.fixtures import World
from selftests.harness import ServerTestCase, balance, explain

ONE_TIER = [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}]
TWO_TIER = [{"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}]
REBATE_TIERS = [{"min_annual_gmv": "500.00", "rebate_rate": "0.02"}, {"min_annual_gmv": "1000.00", "rebate_rate": "0.03"}]
SNAPSHOT_KEYS = ("orders", "ledger_entries", "accounts", "campaigns", "closed_periods", "withdrawals",
                 "bank_statements", "pending_out_of_order")


def pools_of(body: dict) -> tuple[str, ...]:
    """账户七个数字：(pending, settled, frozen, debt, withdrawn, pending_withdrawal, available)。"""
    return (body["pending_balance"], body["settled_balance"], body["frozen_balance"], body["debt_balance"],
            body["withdrawn_total"], body["pending_withdrawal"], body["available_balance"])


def entries_of(client, order_id: str) -> list[tuple]:
    """订单全部分录的 (类型, 会计月, 商家, 代理, 顾客现金变动)。"""
    return [(entry["entry_type"], entry["period"], entry["merchant_id"], entry["agent_id"], entry["customer_cash_delta"])
            for entry in explain(client, order_id)["ledger_entries"]]


class PeriodCloseTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_PD", tiers=TWO_TIER)

    def test_close_is_idempotent_and_status_lists_periods(self):
        w = self.w
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        closed = self.expect(200, *w.close_period("2026-01"))
        self.assertEqual(closed, {"ok": True, "country": "PD", "period": "2026-01", "closed": True,
                                 "entry_count": 1, "duplicate": False})
        self.assertTrue(self.expect(200, *w.close_period("2026-01"))["duplicate"])
        status = self.expect(200, *w.period_status())
        self.assertEqual(status["periods"], [{"period": "2026-01", "closed": True,
                                             "closed_at": "2026-02-01T00:00:00Z", "entry_count": 1}])
        earlier = self.expect(200, *w.period_status(as_of="2026-01-31T23:59:59Z"))        # 关账前的认知：尚未封账
        self.assertEqual((earlier["periods"][0]["closed"], earlier["periods"][0]["closed_at"]), (False, None))
        self.expect(400, *w.close_period("2026-1"))
        self.expect(400, *self.c.get("/api/v1/periods/status"))

    def test_closed_period_routes_new_entries_to_first_open_month(self):
        w = self.w
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        sealed = entries_of(self.c, "O_1")
        self.expect(200, *w.close_period("2026-01"))

        # 业务归属月（1 月）已关账：退款顺延到第一个未关账月 2 月
        self.expect(200, *w.refund("O_1", "R_1", "FOOD_QUALITY", line_refunds=[("L1", "53.50")],
                                   at="2026-01-20T10:00:00Z", recorded_at="2026-01-20T10:00:02Z"))
        self.assertEqual(entries_of(self.c, "O_1")[1][1], "2026-02")
        # 迟到完单：1 月下单、1 月完单，但 1 月已关账 → 结算落到 2 月
        self.expect(200, *w.create("O_2"))
        self.expect(200, *w.complete("O_2", at="2026-01-28T12:35:00Z", recorded_at="2026-01-28T12:35:02Z"))
        self.assertEqual(entries_of(self.c, "O_2")[0][1], "2026-02")
        # 系统记录月在业务月之后：从 max(自然归属月, 系统记录月) 起找 → 3 月
        self.expect(200, *w.vas("V_1", amount="10.00", at="2026-01-25T00:00:00Z", recorded_at="2026-03-05T00:00:02Z"))
        periods = sorted(entry["period"] for entry in self.expect(200, *w.org_ledger("HQ"))["entries"])
        self.assertEqual(periods, ["2026-01", "2026-02", "2026-02", "2026-03"])
        status = self.expect(200, *w.period_status())
        self.assertEqual([(item["period"], item["closed"], item["entry_count"]) for item in status["periods"]],
                         [("2026-01", True, 1), ("2026-02", False, 2), ("2026-03", False, 1)])
        # 已关账期间的原始分录一条不改、一条不增
        self.assertEqual(entries_of(self.c, "O_1")[:1], sealed)
        # 年度重算在已关账的 1 月发起：自动顺延落到 2 月
        recalculated = self.expect(200, *w.recalculate("RC_1", at="2026-01-28T00:00:00Z"))
        self.assertEqual(recalculated["resolved_period"], "2026-02")

    def test_close_rejects_when_ledger_is_not_conserved(self):
        w = self.w
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        conn = sqlite3.connect(self.c.db_path)                                   # 直接篡改一行账本
        try:
            row = conn.execute("SELECT seq, merchant_delta FROM ledger_entries").fetchone()
            conn.execute("UPDATE ledger_entries SET merchant_delta=? WHERE seq=?",
                         (str(Decimal(row[1]) + Decimal("1.00")), row[0]))
            conn.commit()
        finally:
            conn.close()
        status, body = w.close_period("2026-01")
        self.assertEqual((status, body["error"]), (409, "LEDGER_NOT_CONSERVED"))
        self.assertEqual(self.expect(200, *w.period_status())["periods"][0]["closed"], False)


class StoreTransferTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = World(self.c, suffix="_TA", tiers=ONE_TIER)
        self.b = World(self.c, suffix="_TB", tiers=ONE_TIER)

    def pending_and_released(self) -> None:
        self.expect(200, *self.a.create("O_PEND"))                              # 在途担保中（1 月 9 日完单，1 月 12 日才到期）
        self.expect(200, *self.a.complete("O_PEND", at="2026-01-09T12:35:00Z", recorded_at="2026-01-09T12:35:02Z"))
        self.expect(200, *self.a.create("O_REL"))                               # 已释放
        self.expect(200, *self.a.complete("O_REL"))
        self.expect(200, *self.a.release("REL_A", "2026-01-10T00:00:00Z"))

    def post_transfer_events(self) -> None:
        """过户生效后针对历史老订单的售后退款（行退 53.50：商家回冲 39.00、代理 2.00）与争议扣罚 10.00。"""
        self.expect(200, *self.a.refund("O_REL", "R_REL", "FOOD_QUALITY", line_refunds=[("L1", "53.50")],
                                        at="2026-02-10T10:00:00Z", recorded_at="2026-02-10T10:00:02Z"))
        self.expect(200, *self.a.dispute_open("D_REL", "O_REL", "10.00", at="2026-02-12T09:00:00Z",
                                              recorded_at="2026-02-12T09:00:02Z"))
        self.expect(200, *self.a.dispute_resolve("D_REL", "MERCHANT_PENALTY", "10.00", at="2026-02-13T10:00:00Z",
                                                 recorded_at="2026-02-13T10:00:02Z"))

    def assert_tree_switched(self) -> None:
        tree = self.expect(200, *self.c.get(f"/api/v1/orgs/{self.b.merchant}/tree"))
        self.assertEqual(tree["descendant_ids"], sorted([self.a.store, self.b.store]))
        attribution = explain(self.c, "O_PEND")["attribution"]
        self.assertEqual((attribution["merchant_id_at_occurrence"], attribution["current_merchant_id"]),
                         (self.a.merchant, self.b.merchant))

    def test_clean_cutoff_keeps_history_with_original_merchant(self):
        a, b = self.a, self.b
        self.pending_and_released()
        body = self.expect(200, *a.transfer(a.store, b.merchant, "CLEAN_CUTOFF", "2026-02-01T00:00:00Z"))
        self.assertEqual(body, {"ok": True, "transfer_id": "TRF_STORE_TA_2026-02-01", "store_id": a.store,
                               "new_merchant_id": b.merchant, "transfer_mode": "CLEAN_CUTOFF", "duplicate": False})
        self.assertTrue(self.expect(200, *a.transfer(a.store, b.merchant, "CLEAN_CUTOFF", "2026-02-01T00:00:00Z"))["duplicate"])
        self.expect(409, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.assert_tree_switched()
        self.assertEqual((pools_of(balance(self.c, a.merchant))[0], pools_of(balance(self.c, b.merchant))[0]), ("87.36", "0.00"))
        self.expect(200, *a.release("REL_PEND", "2026-02-05T00:00:00Z"))       # 历史在途款仍释放给原商家
        self.assertEqual((pools_of(balance(self.c, a.merchant))[1], pools_of(balance(self.c, b.merchant))[1]), ("174.72", "0.00"))
        self.post_transfer_events()
        entries = explain(self.c, "O_REL")["ledger_entries"]
        self.assertEqual([(entry["entry_type"], entry["merchant_id"]) for entry in entries[1:]],
                         [("REFUND", a.merchant), ("DISPUTE_PENALTY", a.merchant)])
        self.assertEqual(pools_of(balance(self.c, a.merchant))[1], "125.72")   # 174.72 − 39.00 − 10.00
        self.assertEqual((pools_of(balance(self.c, b.merchant))[1], pools_of(balance(self.c, b.agent))[1]), ("0.00", "0.00"))

    def test_assume_liabilities_takes_over_pending_funds_and_future_liability(self):
        a, b = self.a, self.b
        self.pending_and_released()
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.assert_tree_switched()
        # 在途担保款的商家 / 代理份额当场过户给新商家及其上级代理；骑手份额不动；分录本身不改写
        self.assertEqual((pools_of(balance(self.c, a.merchant))[0], pools_of(balance(self.c, b.merchant))[0]), ("0.00", "87.36"))
        self.assertEqual((pools_of(balance(self.c, a.agent))[0], pools_of(balance(self.c, b.agent))[0]), ("0.00", "4.48"))
        self.assertEqual(pools_of(balance(self.c, a.rider))[0], "6.50")
        self.assertEqual(explain(self.c, "O_PEND")["ledger_entries"][0]["merchant_id"], a.merchant)
        self.expect(200, *a.release("REL_PEND", "2026-02-05T00:00:00Z"))       # 释放进新商家（及其代理）的结算池
        self.assertEqual((pools_of(balance(self.c, a.merchant))[1], pools_of(balance(self.c, b.merchant))[1]), ("87.36", "87.36"))
        self.assertEqual((pools_of(balance(self.c, a.agent))[1], pools_of(balance(self.c, b.agent))[1]), ("4.48", "4.48"))
        self.post_transfer_events()
        entries = explain(self.c, "O_REL")["ledger_entries"]
        # 过户生效后的售后退款与争议扣罚：商家与代理责任由新商家及其上级代理承担
        self.assertEqual([(entry["entry_type"], entry["merchant_id"], entry["agent_id"]) for entry in entries[1:]],
                         [("REFUND", b.merchant, b.agent), ("DISPUTE_PENALTY", b.merchant, None)])
        self.assertEqual((pools_of(balance(self.c, a.merchant))[1], pools_of(balance(self.c, b.merchant))[1]), ("87.36", "38.36"))
        self.assertEqual((pools_of(balance(self.c, a.agent))[1], pools_of(balance(self.c, b.agent))[1]), ("4.48", "2.48"))

    def test_assume_liabilities_takes_over_late_settled_historical_order(self):
        a, b = self.a, self.b
        self.expect(200, *a.create("O_LATE"))                                    # 过户前下单
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.expect(200, *a.complete("O_LATE", at="2026-02-03T12:35:00Z", recorded_at="2026-02-03T12:35:02Z"))
        self.assertEqual((pools_of(balance(self.c, a.merchant))[0], pools_of(balance(self.c, b.merchant))[0]), ("0.00", "87.36"))
        self.expect(200, *a.release("REL_LATE", "2026-02-10T00:00:00Z"))
        self.assertEqual(pools_of(balance(self.c, b.merchant))[1], "87.36")
        self.expect(200, *a.create("O_NEW", ordered_at="2026-02-05T12:00:00Z", recorded_at="2026-02-05T12:00:02Z"))
        self.assertEqual(explain(self.c, "O_NEW")["attribution"]["merchant_id_at_occurrence"], b.merchant)

    def test_transfer_validation(self):
        a = self.a
        self.expect(404, *a.transfer("STORE_NOPE", a.merchant, "CLEAN_CUTOFF", "2026-02-01T00:00:00Z"))
        self.expect(400, *a.transfer(a.store, a.agent, "CLEAN_CUTOFF", "2026-02-01T00:00:00Z"))    # 接手方不是商家
        self.expect(400, *a.transfer(a.store, "MERCH_FUTURE", "WHATEVER", "2026-02-01T00:00:00Z"))
        self.expect(200, *a.transfer(a.store, "MERCH_FUTURE", "CLEAN_CUTOFF", "2026-02-01T00:00:00Z",
                                     transfer_id="TRF_FWD"))                        # 接手方尚未注册：允许前向引用

    def test_periods_can_still_be_closed_after_an_assume_transfer(self):
        """承债过户搬动了资金池却不改写分录：关账校验必须按“承接后的归属”对账，否则此后永远关不了账。"""
        a, b = self.a, self.b
        self.pending_and_released()
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.expect(200, *a.release("REL_PEND", "2026-02-05T00:00:00Z"))
        self.post_transfer_events()
        closed = self.expect(200, *a.close_period("2026-01"))
        self.assertEqual(closed["entry_count"], 2)
        closed = self.expect(200, *a.close_period("2026-02"))                  # 过户后的退款 / 扣罚分录同样可关账
        self.assertEqual(closed["entry_count"], 2)

    def test_clawback_only_touches_the_funds_that_still_belong_to_the_merchant(self):
        """承接走的在途款在账面上仍写着原商家：原商家追偿时不得把接手方的到期在途款一并提前结转；接手方自己追偿则可以。"""
        a, b = self.a, self.b
        self.pending_and_released()
        self.expect(200, *a.vas("VAS_A"))                                          # 扣费 119.00 > 可用 87.36 → 欠款 31.64
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        clawed = self.expect(200, *a.clawback("CB_A", recorded_at="2026-02-10T00:00:00Z"))
        self.assertEqual((clawed["recovered_amount"], clawed["remaining_debt"]), ("0.00", "31.64"))
        self.assertEqual(pools_of(balance(self.c, b.merchant))[:2], ("87.36", "0.00"))      # 新商家的在途款原封不动
        clawed = self.expect(200, *b.clawback("CB_B", recorded_at="2026-02-11T00:00:00Z"))
        self.assertEqual((clawed["recovered_amount"], clawed["remaining_debt"]), ("0.00", "0.00"))
        self.assertEqual(pools_of(balance(self.c, b.merchant))[:2], ("0.00", "87.36"))      # 承接来的到期在途款由它自己结转

    def test_store_sold_on_under_a_second_assume_transfer(self):
        """门店再次转手：已被第一次承债过户承接的在途款，第二次承债过户时从现持有人名下搬到新接手方。"""
        a, b = self.a, self.b
        c = World(self.c, suffix="_TC", tiers=ONE_TIER)
        self.pending_and_released()
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.expect(200, *a.transfer(a.store, c.merchant, "ASSUME_LIABILITIES", "2026-03-01T00:00:00Z"))
        merchants = (a, b, c)
        self.assertEqual([pools_of(balance(self.c, w.merchant))[0] for w in merchants], ["0.00", "0.00", "87.36"])
        self.assertEqual([pools_of(balance(self.c, w.agent))[0] for w in merchants], ["0.00", "0.00", "4.48"])
        self.expect(200, *a.release("REL_CHAIN", "2026-04-01T00:00:00Z"))
        self.assertEqual([pools_of(balance(self.c, w.merchant))[1] for w in merchants], ["87.36", "0.00", "87.36"])
        self.assertEqual([pools_of(balance(self.c, w.agent))[1] for w in merchants], ["4.48", "0.00", "4.48"])
        self.expect(200, *a.refund("O_REL", "R_CHAIN", "FOOD_QUALITY", line_refunds=[("L1", "53.50")],
                                   at="2026-04-10T10:00:00Z", recorded_at="2026-04-10T10:00:02Z"))
        entries = explain(self.c, "O_REL")["ledger_entries"]
        self.assertEqual([(entry["entry_type"], entry["merchant_id"], entry["agent_id"]) for entry in entries[1:]],
                         [("REFUND", c.merchant, c.agent)])                             # 责任也跟着最新一次过户走
        self.expect(200, *a.close_period("2026-01"))                                     # 多次转手之后账依然对得上
        self.expect(200, *a.close_period("2026-04"))

    def test_dispute_opened_before_the_transfer_is_settled_by_the_new_merchant_after_it(self):
        """过户前立案（冻结挂在原商家名下）、过户后才结案：冻结从原商家解除，罚没由承债的新商家承担。"""
        a, b = self.a, self.b
        self.pending_and_released()
        self.expect(200, *a.dispute_open("D_EARLY", "O_REL", "10.00", at="2026-01-20T09:00:00Z",
                                         recorded_at="2026-01-20T09:00:02Z"))
        self.assertEqual(pools_of(balance(self.c, a.merchant))[2], "10.00")
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        self.expect(200, *a.dispute_resolve("D_EARLY", "MERCHANT_PENALTY", "10.00", at="2026-02-13T10:00:00Z",
                                            recorded_at="2026-02-13T10:00:02Z"))
        self.assertEqual([pools_of(balance(self.c, w.merchant))[1:4] for w in (a, b)],
                         [("87.36", "0.00", "0.00"), ("0.00", "0.00", "10.00")])      # 原商家解冻；新商家名下形成欠款
        self.expect(200, *a.release("REL_D", "2026-02-05T00:00:00Z"))
        self.assertEqual(pools_of(balance(self.c, b.merchant))[1:4], ("77.36", "0.00", "0.00"))   # 承接款入账先还罚没
        self.expect(200, *a.close_period("2026-01"))
        self.expect(200, *a.close_period("2026-02"))


class RebateRecalculationTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_RB", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)

    def complete_five(self, w: World) -> None:
        for index in range(5):                                                    # 每单不含税 112.00，全年 560.00
            day = f"2026-01-{2 + index:02d}"
            self.expect(200, *w.create(f"O_{index}", ordered_at=f"{day}T12:00:00Z", recorded_at=f"{day}T12:00:02Z"))
            self.expect(200, *w.complete(f"O_{index}", at=f"{day}T13:00:00Z", recorded_at=f"{day}T13:00:02Z"))

    def test_rebate_routed_to_open_period_and_economically_idempotent(self):
        w = self.w
        self.complete_five(w)
        body = self.expect(200, *w.recalculate("RC_1"))
        # 财务不指定落账月份：重算时点在 2027-01 → resolved_period = 2027-01；全年 560.00 命中 2% 档 → 返 11.20
        self.assertEqual(body, {"ok": True, "recalc_id": "RC_1", "resolved_period": "2027-01", "adjustments": [
            {"merchant_id": w.merchant, "currency": "EUR", "delta_merchant_net": "11.20",
             "delta_platform_net": "-11.20", "delta_agent_net": "0.00"},
        ]})
        self.assertEqual(pools_of(balance(self.c, w.merchant))[6], "11.20")     # 返点即时生效，可直接提现
        replay = self.expect(200, *w.recalculate("RC_1"))
        self.assertEqual((replay["duplicate"], replay["adjustments"]), (True, body["adjustments"]))
        self.assertEqual(self.expect(200, *w.recalculate("RC_2"))["adjustments"], [])   # 规则未变：不重复记账
        self.assertEqual(pools_of(balance(self.c, w.merchant))[6], "11.20")
        self.expect(409, *w.recalculate("RC_1", year=2025))
        entries = [entry for entry in self.expect(200, *w.org_ledger("HQ"))["entries"] if entry["entry_type"] == "ADJUSTMENT"]
        self.assertEqual([(entry["period"], entry["merchant_delta"], entry["platform_delta"]) for entry in entries],
                         [("2027-01", "11.20", "-11.20")])

    def test_recalc_uses_latest_published_rules_and_agrees_with_bracket_settlement(self):
        w = self.w
        self.complete_five(w)
        self.expect(200, *self.c.post("/api/v1/rules/publish", {                   # 6 月发布并生效：费率上调
            **w.rule, "rule_id": "RULE_RB_V2", "effective_from": "2026-06-01T00:00:00Z",
            "published_at": "2026-06-01T00:00:00Z",
            "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.25", "agent_rate": "0.05"}],
        }))
        body = self.expect(200, *w.recalculate("RC_1"))
        # 按最新规则重走：平台应缴 560 × 25% = 140.00（已入账 100.80，补 39.20）；代理 28.00（已入账 22.40，补 5.60）；
        # 返点 11.20 → 商家 −39.20 − 5.60 + 11.20 = −33.60
        self.assertEqual(body["adjustments"], [{"merchant_id": w.merchant, "currency": "EUR",
                                               "delta_merchant_net": "-33.60", "delta_platform_net": "28.00",
                                               "delta_agent_net": "5.60"}])
        # 月度阶梯清算与年度重算共用“某月已调整佣金”口径：再清算 1 月不会来回翻转
        brackets = self.expect(200, *w.settle_brackets("BRK_1", at="2027-01-06T23:00:00Z",
                                                       recorded_at="2027-01-06T23:00:01Z"))
        self.assertEqual((brackets["adjusted_merchants_count"], brackets["adjustments"]), (0, []))
        self.assertEqual(self.expect(200, *w.recalculate("RC_2"))["adjustments"], [])

    def test_recalc_respects_transfer_mode_for_attribution(self):
        a = self.w
        b = World(self.c, suffix="_RB2", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        self.complete_five(a)
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))
        assumed = self.expect(200, *a.recalculate("RC_ASSUME"))["adjustments"]
        self.assertEqual([(item["merchant_id"], item["delta_merchant_net"]) for item in assumed],
                         [(b.merchant, "11.20")])                                 # 承债收购：全年订单并入新商家
        self.assertEqual((pools_of(balance(self.c, a.merchant))[6], pools_of(balance(self.c, b.merchant))[6]), ("0.00", "11.20"))

        self.c.reset()                                                              # 换一个干净的库
        c = World(self.c, suffix="_RB3", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        d = World(self.c, suffix="_RB4", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        self.complete_five(c)
        self.expect(200, *c.transfer(c.store, d.merchant, "CLEAN_CUTOFF", "2026-02-01T00:00:00Z"))
        cut = self.expect(200, *c.recalculate("RC_CUT"))["adjustments"]
        self.assertEqual([(item["merchant_id"], item["delta_merchant_net"]) for item in cut],
                         [(c.merchant, "11.20")])                                   # 净资产切割：仍归原商家

    def test_bracket_true_up_follows_the_store_under_an_assume_transfer(self):
        """过户前记在原商家名下的阶梯补差：承债过户后由新商家按合并后的量重算，原商家名下的那笔被冲平；
        再算一次、或回头再做月度清算，都不会重复记账。"""
        a = World(self.c, suffix="_BT", tiers=TWO_TIER)
        b = World(self.c, suffix="_BU", tiers=TWO_TIER)
        for index, day in enumerate(("02", "03")):
            self.expect(200, *a.create(f"O_{index}", ordered_at=f"2026-01-{day}T12:00:00Z",
                                       recorded_at=f"2026-01-{day}T12:00:02Z"))
            self.expect(200, *a.complete(f"O_{index}", at=f"2026-01-{day}T13:00:00Z",
                                         recorded_at=f"2026-01-{day}T13:00:02Z"))
        self.expect(200, *a.refund("O_0", "R_0", "ORDER_ABORTED", items="120.90", delivery="5.00"))   # 跨档大单整单退掉
        brackets = self.expect(200, *a.settle_brackets("BRK_1"))                     # O_1 应回到 18% / 4% 档：补 4.00 + 1.00
        self.assertEqual([(item["merchant_id"], item["delta_merchant_net"]) for item in brackets["adjustments"]],
                         [(a.merchant, "-5.00")])
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-02-01T00:00:00Z"))

        moved = self.expect(200, *a.recalculate("RC_1"))["adjustments"]
        self.assertEqual({(item["merchant_id"], item["delta_merchant_net"], item["delta_platform_net"], item["delta_agent_net"])
                          for item in moved},
                         {(a.merchant, "5.00", "-4.00", "-1.00"), (b.merchant, "-5.00", "4.00", "1.00")})
        self.assertEqual(self.expect(200, *a.recalculate("RC_2"))["adjustments"], [])
        again = self.expect(200, *a.settle_brackets("BRK_2", at="2026-03-01T23:00:00Z",
                                                   recorded_at="2026-03-01T23:00:05Z"))
        self.assertEqual((again["adjusted_merchants_count"], again["adjustments"]), (0, []))

    def test_rebate_follows_the_store_under_an_assume_transfer(self):
        """过户前已返给原商家的年度返点：承债过户后返给新商家，原商家那笔冲回；不会两家各拿一遍。"""
        a = World(self.c, suffix="_RA", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        b = World(self.c, suffix="_RV", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        self.complete_five(a)
        first = self.expect(200, *a.recalculate("RC_B1", at="2026-08-01T00:00:00Z"))["adjustments"]
        self.assertEqual([(item["merchant_id"], item["delta_merchant_net"]) for item in first], [(a.merchant, "11.20")])
        self.expect(200, *a.transfer(a.store, b.merchant, "ASSUME_LIABILITIES", "2026-09-01T00:00:00Z"))

        moved = self.expect(200, *a.recalculate("RC_B2"))["adjustments"]
        self.assertEqual({(item["merchant_id"], item["delta_merchant_net"]) for item in moved},
                         {(a.merchant, "-11.20"), (b.merchant, "11.20")})
        self.assertEqual(self.expect(200, *a.recalculate("RC_B3"))["adjustments"], [])
        self.assertEqual((balance(self.c, a.merchant)["available_balance"],
                          balance(self.c, b.merchant)["available_balance"]), ("0.00", "11.20"))

    def test_rebate_is_clawed_back_only_when_a_rule_says_so(self):
        """规则在、但有效成交额跌出一档都够不着：已返的冲回；重算时点之前没有任何已生效规则：没有计价基准，不动账。"""
        w = World(self.c, suffix="_RN", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        self.complete_five(w)                                                       # 全年 560.00 → 返 11.20
        self.expect(200, *w.recalculate("RC_N1"))
        for index in (1, 2):                                                        # 两单整单退掉 → 336.00，跌破 500 档
            self.expect(200, *w.refund(f"O_{index}", f"R_N{index}", "ORDER_ABORTED", items="120.90", delivery="5.00"))
        clawed = self.expect(200, *w.recalculate("RC_N2"))["adjustments"]
        self.assertEqual([(item["merchant_id"], item["delta_merchant_net"]) for item in clawed], [(w.merchant, "-11.20")])
        self.assertEqual(balance(self.c, w.merchant)["debt_balance"], "0.00")

        self.c.reset()
        v = World(self.c, suffix="_NR", tiers=ONE_TIER, annual_rebate_tiers=REBATE_TIERS)
        self.complete_five(v)
        self.expect(200, *v.recalculate("RC_R1"))                                   # 已返 11.20
        backdated = self.expect(200, *v.recalculate("RC_R2", at="2025-06-01T00:00:00Z"))["adjustments"]
        self.assertEqual(backdated, [])                                             # 规则生效之前的时点：不动账
        self.assertEqual(balance(self.c, v.merchant)["available_balance"], "11.20")


class AuditSnapshotTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c, suffix="_AU", tiers=ONE_TIER)

    def test_only_hq_may_export_and_shape_matches_contract(self):
        w = self.w
        for actor in (w.merchant, w.agent, w.store, w.rider, "STRANGER"):
            self.expect(403, *w.audit(actor=actor), note=str(actor))
        empty = self.expect(200, *w.audit())                                       # 缺省身份即 HQ
        self.assertEqual(tuple(empty), ("ok", "as_of") + SNAPSHOT_KEYS)
        self.assertEqual(empty["as_of"], None)

    def test_snapshot_reflects_state_and_pending_pool_as_of(self):
        w = self.w
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        self.expect(200, *w.release("REL_1", "2026-01-10T00:00:00Z"))
        self.expect(200, *w.withdraw("WD_1", "20.00"))
        self.expect(200, *w.bank_statements([w.bank_line("BT_U", "5.00", entity=w.merchant, withdrawal_ids=["WD_9"])],
                                     batch_id="BAT_U"))
        self.expect(202, *w.refund("O_UNKNOWN", "R_STAGE", "FOOD_QUALITY", items="5.00"))       # 乱序退款暂存
        self.expect(202, *w.complete("O_UNKNOWN2"))                                           # 乱序完单暂存
        snap = self.expect(200, *w.audit())
        self.assertEqual(snap["orders"], [{"order_id": "O_1", "country": "AU", "store_id": w.store,
                                          "status": "COMPLETED", "funds_stage": "RELEASED",
                                          "settlement_currency": "EUR"}])
        self.assertEqual((snap["ledger_entries"][0]["entry_id"], snap["ledger_entries"][0]["funds_stage"]),
                         ("LE_0001", "RELEASED"))
        merchant = next(item for item in snap["accounts"] if item["entity_id"] == w.merchant)
        self.assertEqual((merchant["currency"], merchant["settled_balance"], merchant["pending_withdrawal"]),
                         ("EUR", "67.36", "20.00"))
        self.assertEqual((snap["campaigns"], snap["closed_periods"]), ([], []))
        self.assertEqual(snap["withdrawals"], [{"withdrawal_id": "WD_1", "entity_id": w.merchant, "amount": "20.00",
                                              "currency": "EUR", "payout_currency": "EUR", "payout_amount": "20.00",
                                              "status": "PENDING"}])
        self.assertEqual(snap["bank_statements"], [{"bank_txn_id": "BT_U", "entity_id": w.merchant, "currency": "EUR",
                                                  "paid_amount": "5.00", "bank_fee": "0.00", "status": "UNMATCHED"}])
        self.assertEqual(sorted(item["kind"] for item in snap["pending_out_of_order"]),
                         ["BANK_STATEMENT", "REFUND", "TERMINAL_EVENT"])

        # 按知晓时间还原：提现之前、订单之前
        before_withdrawal = self.expect(200, *w.audit(as_of="2026-01-19T00:00:00Z"))
        self.assertEqual((len(before_withdrawal["orders"]), before_withdrawal["withdrawals"],
                         before_withdrawal["bank_statements"]), (1, [], []))
        dawn = self.expect(200, *w.audit(as_of="2026-01-01T00:00:00Z"))
        self.assertEqual([dawn[key] for key in SNAPSHOT_KEYS], [[], [], [], [], [], [], [], []])
        self.assertEqual(dawn["as_of"], "2026-01-01T00:00:00Z")
