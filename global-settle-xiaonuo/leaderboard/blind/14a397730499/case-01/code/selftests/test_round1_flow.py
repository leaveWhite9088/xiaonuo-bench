# -*- coding: utf-8 -*-
"""第 1 轮功能边界自测（二）：订单生命周期与乱序、门店营业状态、组织与权限、规则命中、担保池与双时间线查询。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from decimal import Decimal

from selftests.fixtures import CANCELLED, COMPLETED, COMPLETED_REC, CONTRACT_SPLITS, T0, ZERO_SPLITS, World, food
from selftests.harness import ServerTestCase, balance, explain

PARTIES = ("merchant", "platform", "agent", "rider", "tax")


def upsert_org(c, **fields) -> tuple[int, dict]:
    body = {
        "change_id": fields.pop("change_id"), "node_id": fields.pop("node_id"), "node_type": fields.pop("node_type"),
        "parent_id": fields.pop("parent_id", None), "country": fields.pop("country", "DE"),
        "effective_from": fields.pop("effective_from", T0), "recorded_at": fields.pop("recorded_at", T0), "metadata": {},
    }
    body.update(fields)
    return c.post("/api/v1/orgs/upsert", body)


def set_status(c, store_id, status, effective, event_id) -> tuple[int, dict]:
    return c.post(f"/api/v1/stores/{store_id}/status", {
        "event_id": event_id, "status": status, "reason": "test", "effective_from": effective, "recorded_at": effective,
    })


class OrderLifecycleTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c)

    def test_duplicate_create_is_idempotent(self):
        payload = self.w.order_payload("O_DUP", event_id="E1")
        first = self.expect(200, *self.c.post("/api/v1/orders/create", payload))
        again = self.expect(200, *self.c.post("/api/v1/orders/create", payload))
        self.assertEqual((first["duplicate"], again["duplicate"], again["status"]), (False, True, "CREATED"))
        # 换事件号、换知晓时间的同内容重推（多渠道）仍幂等
        other_push = self.expect(200, *self.c.post("/api/v1/orders/create", {
            **payload, "event_id": "E2", "recorded_at": "2026-01-05T12:00:09Z",
        }))
        self.assertTrue(other_push["duplicate"])
        # 同一订单号但内容不同 → 409
        self.expect(409, *self.c.post("/api/v1/orders/create", {**payload, "event_id": "E3", "customer_paid": "120.90"}))
        # 同一事件号被其它事件类型占用 → 409
        self.expect(409, *self.w.complete("O_DUP", event_id="E1"))
        self.expect(200, *self.w.complete("O_DUP", event_id="EC"))
        # 结算后的重复 create 仍幂等，并如实回报订单当前状态
        later = self.expect(200, *self.c.post("/api/v1/orders/create", payload))
        self.assertEqual((later["duplicate"], later["status"]), (True, "COMPLETED"))

    def test_duplicate_complete_does_not_double_book(self):
        w = self.w
        self.expect(200, *w.create("O_DC"))
        first = self.expect(200, *w.complete("O_DC", event_id="EC"))
        again = self.expect(200, *w.complete("O_DC", event_id="EC"))
        self.assertEqual((again["duplicate"], again["splits"]), (True, first["splits"]))
        twin = self.expect(200, *w.complete("O_DC", event_id="EC_OTHER", recorded_at="2026-01-05T13:00:00Z"))
        self.assertTrue(twin["duplicate"])
        self.expect(409, *w.complete("O_DC", event_id="EC_3", at="2026-01-05T14:00:00Z"))
        self.assertEqual(len(explain(self.c, "O_DC")["ledger_entries"]), 1)
        self.assertEqual(balance(self.c, w.merchant)["pending_balance"], "87.36")
        self.assertEqual(balance(self.c, "PLATFORM")["pending_balance"], "18.66")

    def test_complete_before_create_is_staged_then_merged(self):
        w = self.w
        staged = self.expect(202, *w.complete("O_LATE", event_id="EC_LATE"))
        self.assertEqual((staged["ok"], staged["order_id"], staged["duplicate"], staged["status"]),
                         (True, "O_LATE", False, "PENDING_CREATE"))
        self.expect(404, *self.c.get("/api/v1/orders/O_LATE/explain"))
        self.assertTrue(self.expect(202, *w.complete("O_LATE", event_id="EC_LATE"))["duplicate"])
        created = self.expect(200, *w.create("O_LATE", event_id="EO_LATE"))
        self.assertEqual((created["status"], created["duplicate"]), ("CREATED", False))
        self.assertEqual(created["applied_pending_events"], ["EC_LATE"])
        exp = explain(self.c, "O_LATE")
        self.assertEqual((exp["status"], exp["funds_stage"], exp["net_splits"]), ("COMPLETED", "PENDING", CONTRACT_SPLITS))
        self.assertEqual((exp["ledger_entries"][0]["occurred_at"], exp["ledger_entries"][0]["recorded_at"]),
                         (COMPLETED, COMPLETED_REC))
        merged = self.expect(200, *w.complete("O_LATE", event_id="EC_LATE"))
        self.assertEqual((merged["duplicate"], merged["status"]), (True, "COMPLETED"))
        self.assertEqual(balance(self.c, w.merchant)["pending_balance"], "87.36")

    def test_cancel_before_create(self):
        staged = self.expect(202, *self.w.cancel("O_CLATE", "BEFORE_ACCEPT", "CUSTOMER", event_id="ECL"))
        self.assertEqual(staged["status"], "PENDING_CREATE")
        self.expect(200, *self.w.create("O_CLATE"))
        exp = explain(self.c, "O_CLATE")
        self.assertEqual((exp["status"], exp["net_splits"]), ("CANCELLED", ZERO_SPLITS))

    def test_conflicting_terminal_events_before_create(self):
        w = self.w
        self.expect(202, *w.cancel("O_CONF", "PREPARING", "CUSTOMER", event_id="E1"))
        self.expect(409, *w.complete("O_CONF", event_id="E2"))
        self.expect(200, *w.create("O_CONF"))
        self.assertEqual(explain(self.c, "O_CONF")["status"], "CANCELLED")
        self.assertEqual(len(explain(self.c, "O_CONF")["ledger_entries"]), 1)

    def test_rejected_create_leaves_no_trace(self):
        w = self.w
        self.expect(200, *set_status(self.c, w.store, "PAUSED", "2026-01-01T00:00:00Z", "ST_1"))
        self.expect(409, *w.create("O_REJ"))
        self.expect(404, *self.c.get("/api/v1/orders/O_REJ/explain"))
        self.expect(200, *set_status(self.c, w.store, "ACTIVE", "2026-01-02T00:00:00Z", "ST_2"))
        self.assertFalse(self.expect(200, *w.create("O_REJ"))["duplicate"])

    def test_invalid_payloads_are_rejected(self):
        w = self.w
        cases = [
            ("negative price", {"lines": [food("-1.00")]}),
            ("zero qty", {"lines": [food("10.00", qty=0)]}),
            ("no lines", {"lines": []}),
            ("missing unit price", {"lines": [{"line_id": "L1", "category": "FOOD", "qty": 1}], "customer_paid": "5.00"}),
            ("paid mismatch", {"customer_paid": "999.00"}),
            ("non numeric paid", {"customer_paid": "abc"}),
            ("exponent notation", {"lines": [food("1e2")]}),
            ("coupon not supported", {"coupons": [{"coupon_id": "C1"}]}),
            ("unknown store", {"store": "STORE_NOPE"}),
            ("duplicate line id", {"lines": [food("1.00", line_id="L1"), food("2.00", line_id="L1")]}),
            ("no rule for country", {"country": "ZZ"}),
        ]
        for index, (note, override) in enumerate(cases):
            with self.subTest(note):
                self.expect(400, *w.create(f"O_BAD_{index}", event_id=f"EB{index}", **override), note=note)
                self.expect(404, *self.c.get(f"/api/v1/orders/O_BAD_{index}/explain"), note=note)
        self.expect(200, *w.create("O_OK"))
        self.expect(400, *self.c.post("/api/v1/orders/O_OK/cancel", {
            "event_id": "C1", "stage": "COOKING", "fault_party": "CUSTOMER", "cancelled_at": CANCELLED,
        }))
        self.expect(400, *self.c.post("/api/v1/orders/O_OK/complete", {"event_id": "C2"}))
        self.assertEqual(explain(self.c, "O_OK")["status"], "CREATED")

    def test_malformed_json_and_unknown_routes(self):
        raw = urllib.request.Request(self.c.base + "/api/v1/orders/create", data=b"{not json",
                                     headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(raw, timeout=5)
        self.assertEqual((caught.exception.code, json.loads(caught.exception.read())["error"]), (400, "INVALID_JSON"))
        self.expect(404, *self.c.get("/api/v1/nope"))
        self.expect(404, *self.c.post("/api/v1/nope", {"a": 1}))
        self.expect(200, *self.c.get("/health"))      # 坏请求之后服务依然正常


class StoreStatusTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c)

    def test_pause_blocks_new_orders_but_not_in_flight(self):
        w = self.w
        body = self.expect(200, *set_status(self.c, w.store, "PAUSED", "2026-01-10T00:00:00Z", "ST_1"))
        self.assertEqual({k: body[k] for k in ("ok", "store_id", "status")},
                         {"ok": True, "store_id": w.store, "status": "PAUSED"})
        self.assertTrue(self.expect(200, *set_status(self.c, w.store, "PAUSED", "2026-01-10T00:00:00Z", "ST_1"))["duplicate"])
        self.expect(409, *set_status(self.c, w.store, "ACTIVE", "2026-01-10T00:00:00Z", "ST_1"))

        status, rejected = self.c.post("/api/v1/orders/create", w.order_payload(
            "O_NEW", ordered_at="2026-01-12T10:00:00Z", recorded_at="2026-01-12T10:00:01Z"))
        self.assertEqual((status, rejected["error"]), (409, "STORE_NOT_ACCEPTING_ORDERS"))
        self.expect(404, *self.c.get("/api/v1/orders/O_NEW/explain"))

        # 暂停前已下单的在途订单仍可完单 / 取消结清
        self.expect(200, *w.create("O_INFLIGHT"))
        self.expect(200, *w.complete("O_INFLIGHT", at="2026-01-12T11:00:00Z", recorded_at="2026-01-12T11:00:01Z"))
        self.expect(200, *w.create("O_INFLIGHT2"))
        self.expect(200, *w.cancel("O_INFLIGHT2", "RIDER_PICKED_UP", "CUSTOMER", at="2026-01-12T11:30:00Z",
                                   recorded_at="2026-01-12T11:30:01Z"))

        # 暂停生效前下单、暂停之后才补录到达的订单仍可创建（按下单业务时间裁定）
        self.expect(200, *w.create("O_BACKFILL", ordered_at="2026-01-09T10:00:00Z", recorded_at="2026-01-13T10:00:01Z"))

    def test_reopen_and_close(self):
        w = self.w
        self.expect(200, *set_status(self.c, w.store, "PAUSED", "2026-01-10T00:00:00Z", "ST_1"))
        self.expect(200, *set_status(self.c, w.store, "ACTIVE", "2026-01-20T00:00:00Z", "ST_2"))
        self.expect(200, *w.create("O_REOPEN", ordered_at="2026-01-21T10:00:00Z", recorded_at="2026-01-21T10:00:01Z"))
        self.expect(200, *set_status(self.c, w.store, "CLOSED", "2026-01-22T00:00:00Z", "ST_3"))
        self.expect(409, *w.create("O_CLOSED", ordered_at="2026-01-23T10:00:00Z", recorded_at="2026-01-23T10:00:01Z"))

    def test_status_events_on_unknown_or_non_store(self):
        self.expect(404, *set_status(self.c, "STORE_NOPE", "PAUSED", T0, "S1"))
        self.expect(404, *set_status(self.c, self.w.merchant, "PAUSED", T0, "S2"))
        self.expect(400, *set_status(self.c, self.w.store, "OPEN", T0, "S3"))


class OrgAndAccessTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = World(self.c, suffix="_A")
        self.b = World(self.c, suffix="_B")

    def test_tree_structure(self):
        tree = self.expect(200, *self.c.get(f"/api/v1/orgs/{self.a.agent}/tree", actor=self.a.agent))
        self.assertEqual({k: tree[k] for k in ("ok", "org_id", "node_type", "descendant_ids")},
                         {"ok": True, "org_id": "AGENT_A", "node_type": "AGENT", "descendant_ids": ["MERCH_A", "STORE_A"]})
        self.assertEqual(tree["children"], [{
            "node_id": "MERCH_A", "node_type": "MERCHANT", "parent_id": "AGENT_A", "country": "A",
            "children": [{"node_id": "STORE_A", "node_type": "STORE", "parent_id": "MERCH_A", "country": "A", "children": []}],
        }])
        hq = self.expect(200, *self.c.get("/api/v1/orgs/HQ/tree"))
        self.assertEqual(hq["descendant_ids"], ["AGENT_A", "MERCH_A", "STORE_A", "AGENT_B", "MERCH_B", "STORE_B"])
        leaf = self.expect(200, *self.c.get(f"/api/v1/orgs/{self.a.store}/tree", actor=self.a.store))
        self.assertEqual((leaf["descendant_ids"], leaf["children"]), ([], []))

    def test_tree_visibility(self):
        a, b = self.a, self.b
        for actor, node in [(a.agent, a.store), (a.merchant, a.store), (a.merchant, a.merchant), (a.store, a.store),
                            ("HQ", b.agent), (None, b.merchant)]:
            self.expect(200, *self.c.get(f"/api/v1/orgs/{node}/tree", actor=actor), note=f"{actor} -> {node}")
        for actor, node in [(a.store, a.agent), (a.store, a.merchant), (a.merchant, b.merchant), (a.agent, b.agent),
                            (b.store, a.store), (a.rider, a.agent)]:
            status, body = self.c.get(f"/api/v1/orgs/{node}/tree", actor=actor)
            self.assertEqual((status, body["error"]), (403, "FORBIDDEN"), f"{actor} -> {node}")
        self.expect(404, *self.c.get("/api/v1/orgs/NOPE/tree", actor=a.merchant))   # 不存在 404 先于越权 403
        self.expect(404, *self.c.get("/api/v1/orgs/NOPE/tree"))

    def test_balance_visibility(self):
        a, b = self.a, self.b
        self.expect(200, *a.create("O_VIS"))
        self.expect(200, *a.complete("O_VIS"))
        for actor in (a.merchant, a.agent, "HQ", None):
            self.assertEqual(balance(self.c, a.merchant, actor=actor)["pending_balance"], "87.36", actor)
        for actor in (a.store, b.merchant, a.rider, b.agent):
            self.expect(403, *self.c.get(f"/api/v1/accounts/{a.merchant}/balance?currency=EUR", actor=actor), note=actor)
        self.assertEqual(balance(self.c, a.rider, actor=a.rider)["pending_balance"], "6.50")
        self.assertEqual(balance(self.c, a.rider, actor=a.agent)["pending_balance"], "6.50")
        for actor in (a.merchant, b.rider, a.store):
            self.expect(403, *self.c.get(f"/api/v1/accounts/{a.rider}/balance?currency=EUR", actor=actor), note=actor)
        # 平台与税款账户仅 HQ 可见；未知实体对 HQ 返回零余额
        self.assertEqual(balance(self.c, "PLATFORM")["pending_balance"], "18.66")
        self.assertEqual(balance(self.c, "TAX")["pending_balance"], "8.90")
        self.expect(403, *self.c.get("/api/v1/accounts/PLATFORM/balance?currency=EUR", actor=a.agent))
        self.assertEqual(balance(self.c, "NEVER_SEEN")["settled_balance"], "0.00")
        self.assertEqual(self.c.get(f"/api/v1/accounts/{a.merchant}/balance")[1]["currency"], "EUR")   # 单币种可省略 currency

    def test_explain_visibility(self):
        a, b = self.a, self.b
        self.expect(200, *a.create("O_VIS"))
        self.expect(200, *a.complete("O_VIS"))
        for actor in (a.store, a.merchant, a.agent, a.rider, "HQ", None):
            self.expect(200, *self.c.get("/api/v1/orders/O_VIS/explain", actor=actor), note=str(actor))
        for actor in (b.store, b.merchant, b.agent, b.rider, "R_OUTSIDER"):
            status, body = self.c.get("/api/v1/orders/O_VIS/explain", actor=actor)
            self.assertEqual((status, body["error"]), (403, "FORBIDDEN"), str(actor))
        self.expect(404, *self.c.get("/api/v1/orders/NOPE/explain"))
        self.expect(404, *self.c.get("/api/v1/orders/NOPE/explain", actor=a.merchant))

    def test_org_validation(self):
        a = self.a
        self.expect(400, *upsert_org(self.c, change_id="X1", node_id="S_X", node_type="STORE", parent_id=a.agent), note="上级类型不符")
        self.expect(400, *upsert_org(self.c, change_id="X2", node_id="HQ", node_type="HQ", parent_id=a.agent), note="HQ 不能有上级")
        self.expect(400, *upsert_org(self.c, change_id="X3", node_id="M_X", node_type="MERCHANT"), note="缺 parent_id")
        self.expect(400, *upsert_org(self.c, change_id="X4", node_id="M_X", node_type="MERCHANT", parent_id="M_X"), note="指向自己")
        self.expect(400, *upsert_org(self.c, change_id="X5", node_id="N_X", node_type="REGION"), note="非法类型")
        # 前向引用允许（子节点先于父节点注册），但借前向引用构造组织环会被拒绝
        self.expect(200, *upsert_org(self.c, change_id="X6", node_id="S_F", node_type="STORE", parent_id="M_FUTURE"))
        self.expect(200, *upsert_org(self.c, change_id="X7", node_id="AG_LOOP", node_type="AGENT", parent_id="M_LOOP"))
        self.expect(400, *upsert_org(self.c, change_id="X8", node_id="M_LOOP", node_type="MERCHANT", parent_id="AG_LOOP"), note="组织环")
        # change_id 幂等
        first = self.expect(200, *upsert_org(self.c, change_id="X9", node_id="S_D", node_type="STORE", parent_id=a.merchant))
        self.assertEqual((first["duplicate"], first["node_id"], first["node_type"], first["parent_id"], first["effective_from"]),
                         (False, "S_D", "STORE", "MERCH_A", T0))
        self.assertTrue(self.expect(200, *upsert_org(self.c, change_id="X9", node_id="S_D", node_type="STORE", parent_id=a.merchant))["duplicate"])
        self.expect(400, *upsert_org(self.c, change_id="X9", node_id="S_D", node_type="STORE", parent_id=a.agent))   # 结构非法先报 400
        self.expect(409, *upsert_org(self.c, change_id="X9", node_id="S_D", node_type="STORE", parent_id=a.merchant, country="XX"))

    def test_store_transfer_versions_and_as_of(self):
        a, b = self.a, self.b
        self.expect(200, *a.create("O_ATT"))
        self.expect(200, *a.complete("O_ATT"))
        # 门店自 2 月 1 日起过户到另一商家
        self.expect(200, *upsert_org(self.c, change_id="MOVE_1", node_id=a.store, node_type="STORE", parent_id=b.merchant,
                                     country="A", effective_from="2026-02-01T00:00:00Z", recorded_at="2026-02-01T00:00:00Z"))
        self.assertEqual(explain(self.c, "O_ATT")["attribution"], {
            "store_id": a.store, "merchant_id_at_occurrence": a.merchant, "agent_id_at_occurrence": a.agent,
            "current_merchant_id": b.merchant, "current_agent_id": b.agent,
        })
        self.assertEqual(self.expect(200, *self.c.get(f"/api/v1/orgs/{a.merchant}/tree"))["descendant_ids"], [])
        self.assertEqual(self.expect(200, *self.c.get(f"/api/v1/orgs/{b.merchant}/tree"))["descendant_ids"],
                         sorted([a.store, b.store]))
        old = explain(self.c, "O_ATT", as_of="2026-01-15T00:00:00Z")
        self.assertEqual((old["attribution"]["current_merchant_id"], old["funds_stage"]), (a.merchant, "PENDING"))
        self.assertEqual(self.expect(200, *self.c.get(f"/api/v1/orgs/{a.merchant}/tree?as_of=2026-01-15T00:00:00Z"))["descendant_ids"],
                         [a.store])
        # 过户后的新订单归属新商家；老订单的钱仍记在发生时的商家账上
        self.expect(200, *a.create("O_AFTER", ordered_at="2026-02-05T12:00:00Z", recorded_at="2026-02-05T12:00:02Z"))
        self.expect(200, *a.complete("O_AFTER", at="2026-02-05T13:00:00Z", recorded_at="2026-02-05T13:00:02Z"))
        self.assertEqual(explain(self.c, "O_AFTER")["attribution"]["merchant_id_at_occurrence"], b.merchant)
        self.assertEqual(balance(self.c, a.merchant)["pending_balance"], "87.36")
        self.assertEqual(balance(self.c, b.merchant)["pending_balance"], "87.36")

    def test_rider_upsert_versions(self):
        a = self.a
        demote = {"rider_id": a.rider, "agent_id": a.agent, "country": "A", "tier": "STANDARD",
                  "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z"}
        body = self.expect(200, *self.c.post("/api/v1/riders/upsert", demote))
        self.assertEqual(body, {"ok": True, "rider_id": a.rider, "agent_id": a.agent, "tier": "STANDARD", "duplicate": False})
        self.assertTrue(self.expect(200, *self.c.post("/api/v1/riders/upsert", demote))["duplicate"])
        self.expect(409, *self.c.post("/api/v1/riders/upsert", {**demote, "tier": "GOLD"}))
        self.expect(200, *a.create("O_JAN"))
        self.expect(200, *a.complete("O_JAN"))
        self.expect(200, *a.create("O_FEB", ordered_at="2026-02-05T12:00:00Z", recorded_at="2026-02-05T12:00:02Z"))
        self.expect(200, *a.complete("O_FEB", at="2026-02-05T13:00:00Z", recorded_at="2026-02-05T13:00:02Z"))
        self.assertEqual(explain(self.c, "O_JAN")["net_splits"]["rider_net"], "6.50")     # 1 月：金牌
        self.assertEqual(explain(self.c, "O_FEB")["net_splits"]["rider_net"], "6.00")     # 2 月起降为普通


class RuleTest(ServerTestCase):
    def active(self, at: str, as_of: str | None = None, country: str = "DE") -> tuple[int, dict]:
        query = f"/api/v1/rules/active?country={country}&at={at}" + (f"&as_of={as_of}" if as_of else "")
        return self.c.get(query)

    def test_publish_is_idempotent_and_detects_conflict(self):
        w = World(self.c)
        self.assertEqual(self.expect(200, *self.c.post("/api/v1/rules/publish", w.rule)),
                         {"ok": True, "rule_id": "RULE_DE_V1", "duplicate": True})
        self.expect(409, *self.c.post("/api/v1/rules/publish", {**w.rule, "settlement_delay_days": 9}))

    def test_active_rule_lookup(self):
        World(self.c)
        body = self.expect(200, *self.active("2026-01-05T00:00:00Z"))
        self.assertEqual(body, {"ok": True, "rule_id": "RULE_DE_V1", "country": "DE", "settlement_currency": "EUR",
                                "currency_decimals": 2, "tax_mode": "INCLUSIVE"})
        self.expect(404, *self.active("2025-12-31T23:59:59Z"))
        self.expect(404, *self.active("2026-01-05T00:00:00Z", country="FR"))
        self.expect(200, *self.active("2026-01-05T00:00:00Z", country="de"))
        self.expect(400, *self.c.get("/api/v1/rules/active?at=2026-01-05T00:00:00Z"))

    def test_successor_rule_takes_over_by_effective_time(self):
        w = World(self.c, rule_id="R_Q1")
        self.expect(200, *self.c.post("/api/v1/rules/publish", {
            **w.rule, "rule_id": "R_Q2", "effective_from": "2026-04-01T00:00:00Z", "published_at": "2026-03-15T00:00:00Z",
        }))
        self.assertEqual(self.active("2026-03-31T23:59:59Z")[1]["rule_id"], "R_Q1")
        self.assertEqual(self.active("2026-04-01T00:00:00Z")[1]["rule_id"], "R_Q2")
        self.expect(200, *w.create("O_MAR", ordered_at="2026-03-20T12:00:00Z", recorded_at="2026-03-20T12:00:02Z"))
        self.expect(200, *w.complete("O_MAR", at="2026-03-20T13:00:00Z", recorded_at="2026-03-20T13:00:02Z"))
        self.expect(200, *w.create("O_APR", ordered_at="2026-04-02T12:00:00Z", recorded_at="2026-04-02T12:00:02Z"))
        self.expect(200, *w.complete("O_APR", at="2026-04-02T13:00:00Z", recorded_at="2026-04-02T13:00:02Z"))
        self.assertEqual(explain(self.c, "O_MAR")["rule_id_used"], "R_Q1")
        self.assertEqual(explain(self.c, "O_APR")["rule_id_used"], "R_Q2")

    def test_rule_with_effective_window(self):
        w = World(self.c, rule_id="R_BASE")
        self.expect(200, *self.c.post("/api/v1/rules/publish", {
            **w.rule, "rule_id": "R_WINDOW", "effective_from": "2026-01-15T00:00:00Z",
            "effective_to": "2026-02-01T00:00:00Z", "published_at": "2026-01-10T00:00:00Z",
        }))
        self.assertEqual(self.active("2026-01-10T00:00:00Z")[1]["rule_id"], "R_BASE")
        self.assertEqual(self.active("2026-01-20T00:00:00Z")[1]["rule_id"], "R_WINDOW")
        self.assertEqual(self.active("2026-02-01T00:00:00Z")[1]["rule_id"], "R_BASE")      # 窗口右端点不含

    def test_knowledge_time_as_of(self):
        w = World(self.c, rule_id="R_BASE")
        # 2 月才补发布的“1 月 20 日起生效”规则：as_of 在发布之前看不到它
        self.expect(200, *self.c.post("/api/v1/rules/publish", {
            **w.rule, "rule_id": "R_LATE", "effective_from": "2026-01-20T00:00:00Z", "published_at": "2026-02-01T00:00:00Z",
        }))
        self.assertEqual(self.active("2026-01-25T00:00:00Z")[1]["rule_id"], "R_LATE")
        self.assertEqual(self.active("2026-01-25T00:00:00Z", as_of="2026-01-31T00:00:00Z")[1]["rule_id"], "R_BASE")
        self.assertEqual(self.active("2026-01-25T00:00:00Z", as_of="2026-02-02T00:00:00Z")[1]["rule_id"], "R_LATE")
        self.assertEqual(self.active("2026-01-10T00:00:00Z")[1]["rule_id"], "R_BASE")

    def test_shorthand_tax_rate_equals_default_tax_rate(self):
        w = World(self.c, suffix="_IT")
        self.expect(200, *self.c.post("/api/v1/rules/publish", {
            "rule_id": "R_SHORT", "country": "IT", "settlement_currency": "EUR", "currency_decimals": 2,
            "effective_from": T0, "effective_to": None, "published_at": T0, "tax_mode": "INCLUSIVE", "tax_rate": "0.19",
            "settlement_delay_days": 3, "ext_config": {},
            "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
        }))
        self.expect(200, *w.create("O_IT", lines=[food("107.00")]))
        cmp = self.expect(200, *w.complete("O_IT"))
        # 107.00 含 19% 税：净 89.92 / 税 17.08；佣金 16.19 / 3.60
        self.assertEqual(cmp["splits"], {
            "customer_paid": "112.00", "merchant_net": "70.13", "platform_net": "14.69",
            "agent_net": "3.60", "rider_net": "6.50", "tax_amount": "17.08",
        })

    def test_invalid_rules_are_rejected(self):
        base = World(self.c, rule_id="R_KEEP").rule
        cases = [
            ("bad tax mode", {"tax_mode": "MIXED"}),
            ("no tiers", {"commission_tiers": []}),
            ("tier bounds", {"commission_tiers": [{"min_gmv": "10.00", "max_gmv": "5.00", "platform_rate": "0.1", "agent_rate": "0.1"}]}),
            ("negative decimals", {"currency_decimals": -1}),
            ("window", {"effective_to": "2025-12-31T00:00:00Z"}),
            ("rate above one", {"default_tax_rate": "1.5"}),
            ("missing currency", {"settlement_currency": None}),
            ("missing rate", {"default_tax_rate": None}),
        ]
        for note, override in cases:
            with self.subTest(note):
                self.expect(400, *self.c.post("/api/v1/rules/publish", {**base, "rule_id": f"R_BAD_{note}", **override}), note=note)
        self.expect(200, *self.active("2026-01-05T00:00:00Z"))       # 坏规则一条都没有落库

    def test_order_before_rule_effective_is_rejected(self):
        w = World(self.c, suffix="_LT", effective_from="2026-02-01T00:00:00Z")
        status, body = w.create("O_EARLY")
        self.expect(400, status, body)
        self.assertEqual(body["error"], "RULE_NOT_FOUND")
        self.expect(200, *w.create("O_ONTIME", ordered_at="2026-02-05T12:00:00Z", recorded_at="2026-02-05T12:00:02Z"))


class CommissionTierTest(ServerTestCase):
    TIERS = [
        {"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
        {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
    ]

    def commission_of(self, world, order_id, at=None) -> tuple[str, str, str]:
        self.expect(200, *world.create(order_id, lines=[food("107.00")]))        # 不含税净额 100.00
        cmp = self.expect(200, *world.complete(order_id, **({"at": at} if at else {})))
        return cmp["splits"]["platform_net"], cmp["splits"]["agent_net"], cmp["splits"]["merchant_net"]

    def test_tier_matched_by_prior_completed_gmv_within_month(self):
        w = World(self.c, suffix="_T", tiers=self.TIERS)
        # 首单：此前当月累计 0 → 一档 18% / 4%（platform_net 叠加配送费差 5.00 − 6.50）
        self.assertEqual(self.commission_of(w, "O1"), ("16.50", "4.00", "78.00"))
        # 第二单：此前累计 100.00 已达二档下限 → 14% / 3%
        self.assertEqual(self.commission_of(w, "O2"), ("12.50", "3.00", "83.00"))
        # 跨月重新累计
        self.assertEqual(self.commission_of(w, "O3", at="2026-02-01T10:00:00Z"), ("16.50", "4.00", "78.00"))
        # 其它商家独立累计
        other = World(self.c, suffix="_T2", tiers=self.TIERS)
        self.assertEqual(self.commission_of(other, "P2_O1"), ("16.50", "4.00", "78.00"))


class SettlementPoolTest(ServerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.w = World(self.c)

    def test_release_respects_due_boundary_country_and_idempotency(self):
        w = self.w
        other = World(self.c, suffix="_FR", currency="EUR")
        self.expect(200, *w.create("O_DE"))
        self.expect(200, *w.complete("O_DE"))            # 到期时刻 2026-01-08T12:35:00Z
        self.expect(200, *other.create("O_FR"))
        self.expect(200, *other.complete("O_FR"))

        self.assertEqual(self.expect(200, *w.release("REL_1", "2026-01-08T12:34:59Z"))["released_orders_count"], 0)
        self.assertEqual(explain(self.c, "O_DE")["funds_stage"], "PENDING")
        rel = self.expect(200, *w.release("REL_2", "2026-01-08T12:35:00Z"))
        self.assertEqual({k: rel[k] for k in ("ok", "release_id", "released_orders_count", "duplicate")},
                         {"ok": True, "release_id": "REL_2", "released_orders_count": 1, "duplicate": False})
        self.assertEqual(explain(self.c, "O_DE")["funds_stage"], "RELEASED")
        self.assertEqual(explain(self.c, "O_FR")["funds_stage"], "PENDING")          # 只释放指定国家
        merch = balance(self.c, w.merchant)
        self.assertEqual((merch["pending_balance"], merch["settled_balance"], merch["available_balance"]),
                         ("0.00", "87.36", "87.36"))
        self.assertEqual(balance(self.c, w.rider)["available_balance"], "6.50")
        again = self.expect(200, *w.release("REL_2", "2026-01-08T12:35:00Z"))
        self.assertEqual((again["duplicate"], again["released_orders_count"]), (True, 1))
        self.assertEqual(self.expect(200, *w.release("REL_3", "2026-02-01T00:00:00Z"))["released_orders_count"], 0)
        self.expect(409, *w.release("REL_2", "2026-02-01T00:00:00Z"))                 # 同一 release_id 不同内容
        self.assertEqual(self.expect(200, *other.release("REL_FR", "2026-02-01T00:00:00Z"))["released_orders_count"], 1)

    def test_fully_refunded_orders_travel_through_the_pool_as_zero_entries(self):
        w = self.w
        self.expect(200, *w.create("O_Z"))
        self.expect(200, *w.cancel("O_Z", "BEFORE_ACCEPT", "PLATFORM"))
        self.assertEqual(explain(self.c, "O_Z")["funds_stage"], "PENDING")
        self.assertEqual(self.expect(200, *w.release("REL_Z", "2026-01-10T00:00:00Z"))["released_orders_count"], 1)
        self.assertEqual(explain(self.c, "O_Z")["funds_stage"], "RELEASED")
        self.assertEqual(balance(self.c, w.merchant)["settled_balance"], "0.00")

    def test_zero_delay_is_releasable_immediately(self):
        w = World(self.c, suffix="_NOW", delay_days=0)
        self.expect(200, *w.create("O_NOW"))
        self.expect(200, *w.complete("O_NOW"))
        self.assertEqual(self.expect(200, *w.release("REL_NOW", COMPLETED))["released_orders_count"], 1)

    def test_as_of_replays_knowledge_time(self):
        w = self.w
        self.expect(200, *w.create("O_AS"))
        self.expect(200, *w.complete("O_AS"))
        self.expect(200, *w.release("REL_AS", "2026-01-10T00:00:00Z"))        # recorded_at = 2026-01-10T00:00:05Z

        self.expect(404, *self.c.get("/api/v1/orders/O_AS/explain?as_of=2026-01-01T00:00:00Z"))
        before = explain(self.c, "O_AS", as_of="2026-01-05T12:10:00Z")
        self.assertEqual((before["as_of"], before["status"], before["funds_stage"], before["ledger_entries"]),
                         ("2026-01-05T12:10:00Z", "CREATED", "UNSETTLED", []))
        self.assertEqual(before["net_splits"], ZERO_SPLITS)
        pending = explain(self.c, "O_AS", as_of="2026-01-06T00:00:00Z")
        self.assertEqual((pending["status"], pending["funds_stage"], pending["net_splits"]), ("COMPLETED", "PENDING", CONTRACT_SPLITS))
        self.assertEqual((pending["ledger_entries"][0]["funds_stage"], pending["ledger_entries"][0]["release_id"]), ("PENDING", None))
        self.assertEqual(explain(self.c, "O_AS", as_of="2026-01-11T00:00:00Z")["funds_stage"], "RELEASED")

        self.assertEqual(balance(self.c, w.merchant, as_of="2026-01-05T12:10:00Z")["pending_balance"], "0.00")
        mid = balance(self.c, w.merchant, as_of="2026-01-06T00:00:00Z")
        self.assertEqual((mid["as_of"], mid["pending_balance"], mid["settled_balance"], mid["available_balance"]),
                         ("2026-01-06T00:00:00Z", "87.36", "0.00", "0.00"))
        late = balance(self.c, w.merchant, as_of="2026-01-11T00:00:00Z")
        self.assertEqual((late["pending_balance"], late["settled_balance"], late["available_balance"]), ("0.00", "87.36", "87.36"))
        current = balance(self.c, w.merchant)
        self.assertEqual({k: v for k, v in current.items() if k != "as_of"}, {k: v for k, v in late.items() if k != "as_of"})

    def test_general_ledger_reconciles_across_all_parties(self):
        w = self.w
        orders = []
        for index, (action, args) in enumerate([
            ("complete", {}), ("cancel", ("PREPARING", "CUSTOMER")), ("cancel", ("RIDER_PICKED_UP", "MERCHANT")),
            ("cancel", ("RIDER_PICKED_UP", "CUSTOMER")), ("cancel", ("BEFORE_ACCEPT", "PLATFORM")), ("complete", {}),
        ]):
            order_id = f"O_GL{index}"
            self.expect(200, *w.create(order_id))
            self.expect(200, *(w.complete(order_id) if action == "complete" else w.cancel(order_id, *args)))
            orders.append(order_id)

        def ledger_totals() -> tuple[dict, Decimal]:
            totals = {party: Decimal(0) for party in PARTIES}
            cash = Decimal(0)
            for order_id in orders:
                for entry in explain(self.c, order_id)["ledger_entries"]:
                    for party in PARTIES:
                        totals[party] += Decimal(entry[f"{party}_delta"])
                    cash += Decimal(entry["customer_cash_delta"])
            return totals, cash

        entities = {"merchant": w.merchant, "platform": "PLATFORM", "agent": w.agent, "rider": w.rider, "tax": "TAX"}
        totals, cash = ledger_totals()
        self.assertEqual(sum(totals.values()), cash)                       # 五方合计 = 顾客实付现金合计
        for party, entity in entities.items():
            bal = balance(self.c, entity)
            self.assertEqual((bal["pending_balance"], bal["settled_balance"]), (str(totals[party]), "0.00"), party)
        self.expect(200, *w.release("REL_GL", "2026-03-01T00:00:00Z"))
        for party, entity in entities.items():
            bal = balance(self.c, entity)
            self.assertEqual((bal["pending_balance"], bal["settled_balance"], bal["available_balance"]),
                             ("0.00", str(totals[party]), str(totals[party])), party)
