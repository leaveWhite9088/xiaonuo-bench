# -*- coding: utf-8 -*-
"""故障注入自测：任意写入次数阈值、任意命名阶段的中途故障都必须 500 + 完整回滚，且重试幂等。"""
from __future__ import annotations

from selftests.fixtures import T0, World
from selftests.harness import ServerTestCase, explain

class FaultInjectionTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c)
        self.probe_no = 0

    # -------------------- 观测工具 --------------------
    def snapshot(self, order_ids) -> dict:
        """经由接口可见的全部状态：订单解释 + 五方账户。"""
        w = self.w
        entities = sorted({w.merchant, w.agent, w.rider, "PLATFORM", "TAX"})
        return {
            "orders": {oid: self.c.get(f"/api/v1/orders/{oid}/explain")[1] for oid in order_ids},
            "balances": {e: self.c.get(f"/api/v1/accounts/{e}/balance?currency=EUR")[1] for e in entities},
        }

    def probe(self) -> tuple[int, dict]:
        """下一单探针订单（每次换订单号，避免被幂等命中）。"""
        self.probe_no += 1
        return self.c.post("/api/v1/orders/create", self.w.order_payload(f"O_PROBE_{self.probe_no}"))

    def rider_net_probe(self) -> str:
        """用一单探针订单的完单结果观察骑手当前档位。"""
        self.probe_no += 1
        order_id = f"O_RPROBE_{self.probe_no}"
        self.expect(200, *self.w.create(order_id))
        return self.expect(200, *self.w.complete(order_id))["splits"]["rider_net"]

    def active_rule(self) -> str:
        return self.c.get("/api/v1/rules/active?country=DE&at=2026-01-05T00:00:00Z")[1]["rule_id"]

    def assert_faults_roll_back(self, note: str, send, observe, *, min_faults: int = 1, max_writes: int = 120) -> None:
        """X-Fault-After-Writes = 1..N：只要中途中止，可观测状态必须与之前完全一致。"""
        before = observe()
        faults = 0
        for limit in range(1, max_writes + 1):
            status, body = send(fault_after=limit)
            if status == 500:
                self.assertEqual(body["error"], "FAULT_INJECTED", note)
                self.assertEqual(observe(), before, f"{note}: 第 {limit} 次写入前中止后状态被改动")
                faults += 1
            else:
                self.assertEqual(status, 200, f"{note}: 阈值 {limit}: {body}")
                break
        else:
            self.fail(f"{note}: 写入次数超出预期（>{max_writes}）")
        self.assertGreaterEqual(faults, min_faults, f"{note}: 中途故障次数不足")

    # -------------------- 用例 --------------------
    def test_fault_after_writes_on_order_paths(self):
        w = self.w
        self.assert_faults_roll_back(
            "create", lambda fault_after: self.c.post("/api/v1/orders/create", w.order_payload("O_C"), fault_after=fault_after),
            lambda: self.snapshot(["O_C"]), min_faults=1,       # 事件入流后、订单落库前中止
        )
        self.assertEqual(explain(self.c, "O_C")["status"], "CREATED")

        self.assert_faults_roll_back("complete", lambda fault_after: w.complete("O_C", fault_after=fault_after),
                                     lambda: self.snapshot(["O_C"]), min_faults=5)
        self.assertEqual(explain(self.c, "O_C")["status"], "COMPLETED")

        self.expect(200, *w.create("O_X"))
        self.assert_faults_roll_back(
            "cancel", lambda fault_after: w.cancel("O_X", "PREPARING", "CUSTOMER", fault_after=fault_after),
            lambda: self.snapshot(["O_X"]), min_faults=5,
        )
        self.assertEqual(explain(self.c, "O_X")["status"], "CANCELLED")

        orders = [f"O_R{index}" for index in range(4)]
        for order_id in orders:
            self.expect(200, *w.create(order_id))
            self.expect(200, *w.complete(order_id))
        release_body = {"release_id": "REL_F", "country": w.country, "release_until": "2026-02-01T00:00:00Z",
                        "recorded_at": "2026-02-01T00:00:00Z"}
        self.assert_faults_roll_back(
            "release", lambda fault_after: self.c.post("/api/v1/settlements/release", release_body, fault_after=fault_after),
            lambda: self.snapshot(["O_C", "O_X", *orders]), min_faults=2,
        )
        # 此刻国内在途 6 单：O_C 完单、O_X 扣款取消、O_R0..3 完单，一次全部释放
        self.assertEqual([explain(self.c, oid)["funds_stage"] for oid in ["O_C", "O_X", *orders]], ["RELEASED"] * 6)
        replay = self.expect(200, *self.c.post("/api/v1/settlements/release", release_body, fault_after=500))
        self.assertEqual((replay["duplicate"], replay["released_orders_count"]), (True, 6))
        self.assertTrue(self.expect(200, *w.complete("O_C", fault_after=500))["duplicate"])

    def assert_named_fault_rolls_back(self, note: str, send, observe) -> None:
        """X-Fault-Inject（任意命名阶段）：写请求必须 500 且状态不变；不带注入头重试成功。"""
        before = observe()
        for stage in ("FAIL_MID_SETTLEMENT", "unheard-of-stage"):
            status, body = send(fault_stage=stage)
            self.assertEqual((status, body.get("error")), (500, "FAULT_INJECTED"), note)
            self.assertEqual(observe(), before, f"{note}: {stage} 中止后状态被改动")
        self.expect(200, *send(), note=note)

    def test_named_stage_fault_on_master_data_paths(self):
        w = self.w

        def tree_ids():
            return self.expect(200, *self.c.get(f"/api/v1/orgs/{w.agent}/tree"))["descendant_ids"]

        body = {"change_id": "CF", "node_id": "STORE_F", "node_type": "STORE", "parent_id": w.merchant, "country": "DE",
                "effective_from": T0, "recorded_at": T0, "metadata": {}}
        self.assert_named_fault_rolls_back("org upsert", lambda **kw: self.c.post("/api/v1/orgs/upsert", body, **kw), tree_ids)
        self.assertIn("STORE_F", tree_ids())

        def fresh_create_status() -> int:
            return self.probe()[0]

        body = {"event_id": "SF", "status": "PAUSED", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"}
        self.assert_named_fault_rolls_back(
            "store status", lambda **kw: self.c.post(f"/api/v1/stores/{w.store}/status", body, **kw), fresh_create_status,
        )
        self.assertEqual(fresh_create_status(), 409)
        self.expect(200, *self.c.post(f"/api/v1/stores/{w.store}/status", {
            "event_id": "SF_ON", "status": "ACTIVE", "effective_from": "2026-01-02T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
        }))

        body = {"rider_id": w.rider, "agent_id": w.agent, "country": "DE", "tier": "STANDARD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:01Z"}
        self.assert_named_fault_rolls_back(
            "rider upsert", lambda **kw: self.c.post("/api/v1/riders/upsert", body, **kw), self.rider_net_probe,
        )
        self.assertEqual(self.rider_net_probe(), "6.00")

        body = {**w.rule, "rule_id": "RULE_NEW"}
        self.assert_named_fault_rolls_back(
            "rule publish", lambda **kw: self.c.post("/api/v1/rules/publish", body, **kw), self.active_rule,
        )
        self.assertEqual(self.active_rule(), "RULE_NEW")

    def test_named_stage_fault_rolls_back_then_retry_succeeds(self):
        for stage in ("FAIL_MID_SETTLEMENT", "FAIL_AFTER_LEDGER", "whatever-stage"):
            with self.subTest(stage=stage):
                self.c.reset()
                w = self.w = World(self.c)

                status, body = self.c.post("/api/v1/orders/create", w.order_payload("O_N"), fault_stage=stage)
                self.assertEqual((status, body["error"]), (500, "FAULT_INJECTED"))
                self.expect(404, *self.c.get("/api/v1/orders/O_N/explain"))
                self.expect(200, *w.create("O_N"))

                status, body = w.complete("O_N", fault_stage=stage)
                self.assertEqual((status, body["error"]), (500, "FAULT_INJECTED"))
                self.assertEqual(explain(self.c, "O_N")["status"], "CREATED")
                for entity in (w.merchant, w.agent, w.rider, "PLATFORM", "TAX"):
                    self.assertEqual(self.c.get(f"/api/v1/accounts/{entity}/balance?currency=EUR")[1]["pending_balance"], "0.00")
                self.expect(200, *w.complete("O_N"))

                status, body = self.c.post("/api/v1/settlements/release", {
                    "release_id": "REL_N", "country": w.country, "release_until": "2026-02-01T00:00:00Z",
                }, fault_stage=stage)
                self.assertEqual((status, body["error"]), (500, "FAULT_INJECTED"))
                self.assertEqual(explain(self.c, "O_N")["funds_stage"], "PENDING")
                self.assertEqual(self.c.get(f"/api/v1/accounts/{w.merchant}/balance?currency=EUR")[1]["settled_balance"], "0.00")
                self.assertEqual(self.expect(200, *w.release("REL_N", "2026-02-01T00:00:00Z"))["released_orders_count"], 1)

    def test_fault_while_merging_out_of_order_events(self):
        w = self.w
        self.expect(202, *w.complete("O_OOO", event_id="EC_OOO"))        # 终态事件先到并暂存
        status, _ = self.c.post("/api/v1/orders/create", w.order_payload("O_OOO"), fault_after=2)
        self.assertEqual(status, 500)
        self.expect(404, *self.c.get("/api/v1/orders/O_OOO/explain"))    # create 连同汇合结算整体回滚
        self.assertTrue(self.expect(202, *w.complete("O_OOO", event_id="EC_OOO"))["duplicate"])   # 暂存事件仍在
        self.expect(200, *w.create("O_N2"))                               # 旁路订单不受影响
        self.expect(200, *w.create("O_OOO"))
        self.assertEqual(explain(self.c, "O_OOO")["status"], "COMPLETED")
        self.assertEqual(len(explain(self.c, "O_OOO")["ledger_entries"]), 1)
        self.assertEqual(self.c.get(f"/api/v1/accounts/{w.merchant}/balance?currency=EUR")[1]["pending_balance"], "87.36")
