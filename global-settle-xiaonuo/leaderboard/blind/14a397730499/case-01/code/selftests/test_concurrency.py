# -*- coding: utf-8 -*-
"""并发自测：同一事件并发重推只结算一次；不同订单并发结算总额守恒；释放与结算交叉时资金池一致。"""
from __future__ import annotations

import json
import threading
from decimal import Decimal

from selftests.fixtures import World
from selftests.harness import ServerTestCase, balance, explain

PARTIES = ("merchant", "platform", "agent", "rider", "tax")


def run_parallel(jobs: list) -> list:
    """并发执行一组无参函数，原样返回结果或异常。"""
    results: list = [None] * len(jobs)

    def worker(index: int) -> None:
        try:
            results[index] = jobs[index]()
        except Exception as exc:  # noqa: BLE001  把异常带回主线程断言
            results[index] = exc

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(len(jobs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=240)
    return results


class ConcurrencyTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c)

    def entities(self) -> dict[str, str]:
        w = self.w
        return {"merchant": w.merchant, "platform": "PLATFORM", "agent": w.agent, "rider": w.rider, "tax": "TAX"}

    def ledger_totals(self, order_ids) -> tuple[dict, Decimal]:
        totals = {party: Decimal(0) for party in PARTIES}
        cash = Decimal(0)
        for order_id in order_ids:
            for entry in explain(self.c, order_id)["ledger_entries"]:
                for party in PARTIES:
                    totals[party] += Decimal(entry[f"{party}_delta"])
                cash += Decimal(entry["customer_cash_delta"])
        return totals, cash

    def assert_pools(self, order_ids, *, pool: str) -> None:
        totals, cash = self.ledger_totals(order_ids)
        self.assertEqual(sum(totals.values()), cash)
        other = "settled" if pool == "pending" else "pending"
        for party, entity in self.entities().items():
            body = balance(self.c, entity)
            self.assertEqual(Decimal(body[f"{pool}_balance"]), totals[party], party)
            self.assertEqual(Decimal(body[f"{other}_balance"]), Decimal(0), party)

    def assert_all_ok(self, results, expected_status: int = 200) -> None:
        for result in results:
            self.assertIsInstance(result, tuple, result)
            self.assertEqual(result[0], expected_status, result)

    def test_same_event_from_many_threads_settles_exactly_once(self):
        w = self.w
        self.expect(200, *w.create("O_ONCE"))
        results = run_parallel([lambda: w.complete("O_ONCE", event_id="EC_ONCE") for _ in range(32)])
        self.assert_all_ok(results)
        self.assertEqual(len([body for _, body in results if not body["duplicate"]]), 1)
        self.assertEqual(len({json.dumps(body["splits"], sort_keys=True) for _, body in results}), 1)
        self.assertEqual(len(explain(self.c, "O_ONCE")["ledger_entries"]), 1)
        self.assert_pools(["O_ONCE"], pool="pending")

    def test_same_create_from_many_threads_creates_once(self):
        w = self.w
        payload = w.order_payload("O_SAME", event_id="E_SAME")
        results = run_parallel([lambda: self.c.post("/api/v1/orders/create", payload) for _ in range(32)])
        self.assert_all_ok(results)
        self.assertEqual(len([body for _, body in results if not body["duplicate"]]), 1)
        self.expect(200, *w.complete("O_SAME"))
        self.assertEqual(balance(self.c, w.merchant)["pending_balance"], "87.36")

    def test_distinct_orders_settle_concurrently(self):
        w = self.w
        count = 96
        ids = [f"O_P{index}" for index in range(count)]

        def job(order_id: str):
            w.create(order_id)
            return w.complete(order_id)

        results = run_parallel([lambda order_id=order_id: job(order_id) for order_id in ids])
        self.assert_all_ok(results)
        self.assertEqual({explain(self.c, order_id)["status"] for order_id in ids}, {"COMPLETED"})
        entry_ids = [entry["entry_id"] for order_id in ids for entry in explain(self.c, order_id)["ledger_entries"]]
        self.assertEqual(len(set(entry_ids)), count)                       # 分录号全局唯一
        self.assertEqual(balance(self.c, w.merchant)["pending_balance"], str(Decimal("87.36") * count))
        self.assertEqual(balance(self.c, "PLATFORM")["pending_balance"], str(Decimal("18.66") * count))
        self.assert_pools(ids, pool="pending")

    def test_release_racing_with_settlements(self):
        w = self.w
        count = 60
        ids = [f"O_R{index}" for index in range(count)]
        for order_id in ids:
            self.expect(200, *w.create(order_id))
        release_body = {"country": w.country, "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z"}

        jobs = [lambda order_id=order_id: w.complete(order_id) for order_id in ids]
        jobs += [
            (lambda k=k: self.c.post("/api/v1/settlements/release", {**release_body, "release_id": f"REL_RACE_{k}"}))
            for k in range(12)
        ]
        results = run_parallel(jobs)
        self.assert_all_ok(results)
        released = sum(body["released_orders_count"] for _, body in results[count:])
        self.assertEqual({explain(self.c, order_id)["status"] for order_id in ids}, {"COMPLETED"})
        # 交叉期间：无论释放是否抢在结算前面，在途 + 已入账 都恒等于应得
        totals, cash = self.ledger_totals(ids)
        self.assertEqual(cash, Decimal("125.90") * count)
        for party, entity in self.entities().items():
            body = balance(self.c, entity)
            self.assertEqual(Decimal(body["pending_balance"]) + Decimal(body["settled_balance"]), totals[party], party)
        final = self.expect(200, *self.c.post("/api/v1/settlements/release", {**release_body, "release_id": "REL_FINAL"}))
        self.assertEqual(final["released_orders_count"], count - released)
        self.assertEqual({explain(self.c, order_id)["funds_stage"] for order_id in ids}, {"RELEASED"})
        self.assert_pools(ids, pool="settled")

    def test_mixed_workload_under_parallelism(self):
        w = self.w
        threads, per_thread = 8, 12
        expected_status: dict[str, str] = {}

        def job(thread_no: int):
            for k in range(per_thread):
                order_id = f"O_M{thread_no}_{k}"
                w.create(order_id)
                explain(self.c, order_id)
                balance(self.c, w.merchant)
                kind = (thread_no + k) % 3
                if kind == 0:
                    w.complete(order_id)
                    expected_status[order_id] = "COMPLETED"
                elif kind == 1:
                    w.cancel(order_id, "PREPARING", "CUSTOMER")
                    expected_status[order_id] = "CANCELLED"
                else:
                    w.cancel(order_id, "BEFORE_ACCEPT", "PLATFORM")
                    expected_status[order_id] = "CANCELLED"
                # 同一终态事件再推一次：必须幂等
                if kind == 0:
                    w.complete(order_id)
                else:
                    w.cancel(order_id, "PREPARING" if kind == 1 else "BEFORE_ACCEPT", "CUSTOMER" if kind == 1 else "PLATFORM")
                balance(self.c, w.rider)

        results = run_parallel([lambda t=t: job(t) for t in range(threads)])
        for result in results:
            self.assertIsNone(result, result)
        ids = list(expected_status)
        self.assertEqual(len(ids), threads * per_thread)
        for order_id, status in expected_status.items():
            exp = explain(self.c, order_id)
            self.assertEqual((exp["status"], len(exp["ledger_entries"])), (status, 1), order_id)
        self.assert_pools(ids, pool="pending")
