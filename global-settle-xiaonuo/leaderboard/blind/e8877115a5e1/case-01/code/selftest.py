#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自测脚本（DECISIONS 第 4 节 C1–C5 的验证入口）。

覆盖：契约样例逐字段比对、五方守恒、分阶段取消矩阵、价外税/含税、JPY 零小数、
阶梯档位命中、乱序事件暂存汇合、多渠道幂等、越权 403/404、门店停业拒单、
T+N 释放与资金池、as_of 双时间线、事务中途故障注入完整回滚。

运行：python selftest.py
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
FAILURES: list[str] = []


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def req(self, method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        r = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})

    def post(self, path, body=None, headers=None):
        return self.req("POST", path, body if body is not None else {}, headers)

    def get(self, path, headers=None):
        return self.req("GET", path, None, headers)


def check(cond, label):
    if not cond:
        raise AssertionError(label)


def eq(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: 期望 {expected!r} 实际 {actual!r}")


def conservation(splits: dict, label: str) -> None:
    total = sum(Decimal(splits[k]) for k in
                ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq(str(total), str(Decimal(splits["customer_paid"])), f"{label} 五方守恒")


# ------------------------------------------------------------------ 基础数据
def setup_org(c: Client, country="DE", suffix="1"):
    nodes = [
        ("HQ", "HQ", None),
        (f"AG_{suffix}", "AGENT", "HQ"),
        (f"M_{suffix}", "MERCHANT", f"AG_{suffix}"),
        (f"S_{suffix}", "STORE", f"M_{suffix}"),
    ]
    for nid, ntype, pid in nodes:
        st, _ = c.post("/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": country, "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
        eq(st, 200, f"orgs/upsert {nid}")


DE_RULE = {
    "rule_id": "RULE_DE_2026_V1", "country": "DE", "settlement_currency": "EUR",
    "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "published_at": "2026-01-01T00:00:00Z", "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
    "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
    "settlement_delay_days": 3,
    "commission_tiers": [
        {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
        {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
    ],
    "annual_rebate_tiers": [{"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}],
    "ext_config": {},
}

BASKET = [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
]

DELIVERY = {
    "customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
    "distance_surcharge": "1.00", "weather_surcharge": "0.00", "night_surcharge": "0.00",
}


def make_order(c: Client, order_id: str, *, lines=None, delivery=None, customer_paid="125.90",
               rider_id="RIDER_DE_01", store_id="S_1", country="DE", ordered_at="2026-01-05T12:00:00Z",
               tax_charged=None, fx_rate=None, event_id=None, coupons=None):
    return c.post("/api/v1/orders/create", {
        "event_id": event_id or f"EVT_ORD_{order_id}", "channel": "APP", "order_id": order_id,
        "country": country, "store_id": store_id, "rider_id": rider_id, "order_currency": "EUR",
        "lines": lines if lines is not None else BASKET, "tax_charged": tax_charged,
        "coupons": coupons if coupons is not None else [],
        "delivery_pricing": delivery if delivery is not None else DELIVERY,
        "customer_paid": customer_paid, "fx_rate": fx_rate,
        "ordered_at": ordered_at, "recorded_at": ordered_at,
    })


def setup_de(c: Client):
    setup_org(c, "DE", "1")
    st, _ = c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_DE_01", "agent_id": "AG_1", "country": "DE", "tier": "GOLD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "riders/upsert")
    st, _ = c.post("/api/v1/rules/publish", DE_RULE)
    eq(st, 200, "rules/publish")


# ------------------------------------------------------------------ 场景
def scenario_contract_examples(c: Client):
    setup_de(c)
    st, r = make_order(c, "ORD_1001")
    eq(st, 200, "create ORD_1001")
    eq(r["status"], "CREATED", "create status")
    st, r = c.post("/api/v1/orders/ORD_1001/complete", {
        "event_id": "EVT_CMP_1001", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq(st, 200, "complete ORD_1001")
    eq(r["splits"], {
        "customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66",
        "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90",
    }, "契约样例 #08 分账")
    conservation(r["splits"], "ORD_1001")

    st, r = make_order(c, "ORD_1002")
    eq(st, 200, "create ORD_1002")
    st, r = c.post("/api/v1/orders/ORD_1002/cancel", {
        "event_id": "EVT_CAN_1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z",
    })
    eq(st, 200, "cancel ORD_1002")
    eq(r["splits"], {
        "customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05",
        "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67",
    }, "契约样例 #09 分账")
    conservation(r["splits"], "ORD_1002")

    st, exp = c.get("/api/v1/orders/ORD_1001/explain", {"X-Actor-Id": "HQ"})
    eq(st, 200, "explain ORD_1001")
    eq(exp["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"}, "税目明细")
    eq(exp["attribution"]["merchant_id_at_occurrence"], "M_1", "归属商家")
    eq(exp["rule_id_used"], "RULE_DE_2026_V1", "命中规则")
    eq(exp["fx_rate_used"], "1.0000", "汇率")
    eq(len(exp["ledger_entries"]), 1, "分录条数")
    eq(exp["ledger_entries"][0]["entry_id"], "LE_0001", "分录编号")
    eq(exp["ledger_entries"][0]["period"], "2026-01", "账期")


def scenario_cancel_matrix(c: Client):
    cases = [
        ("BEFORE_ACCEPT", "CUSTOMER", {"customer_paid": "0.00", "merchant_net": "0.00",
                                       "platform_net": "0.00", "agent_net": "0.00",
                                       "rider_net": "0.00", "tax_amount": "0.00"}),
        ("BEFORE_ACCEPT", "MERCHANT", {"customer_paid": "0.00", "merchant_net": "0.00",
                                       "platform_net": "0.00", "agent_net": "0.00",
                                       "rider_net": "0.00", "tax_amount": "0.00"}),
        ("PREPARING", "PLATFORM", {"customer_paid": "0.00", "merchant_net": "0.00",
                                   "platform_net": "0.00", "agent_net": "0.00",
                                   "rider_net": "0.00", "tax_amount": "0.00"}),
        ("RIDER_PICKED_UP", "PLATFORM", {"customer_paid": "0.00", "merchant_net": "0.00",
                                         "platform_net": "0.00", "agent_net": "0.00",
                                         "rider_net": "0.00", "tax_amount": "0.00"}),
        ("PREPARING", "MERCHANT", {"customer_paid": "0.00", "merchant_net": "0.00",
                                   "platform_net": "0.00", "agent_net": "0.00",
                                   "rider_net": "0.00", "tax_amount": "0.00"}),
        ("RIDER_PICKED_UP", "MERCHANT", {"customer_paid": "0.00", "merchant_net": "-5.00",
                                         "platform_net": "0.00", "agent_net": "0.00",
                                         "rider_net": "5.00", "tax_amount": "0.00"}),
    ]
    for i, (stage, fault, expected) in enumerate(cases):
        oid = f"CANCEL_{i}"
        st, _ = make_order(c, oid, customer_paid="125.90")
        eq(st, 200, f"create {oid}")
        st, r = c.post(f"/api/v1/orders/{oid}/cancel", {
            "event_id": f"EVT_CAN_{oid}", "stage": stage, "fault_party": fault,
            "cancelled_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:01Z",
        })
        eq(st, 200, f"cancel {oid} {stage}/{fault}")
        eq(r["splits"], expected, f"取消矩阵 {stage}/{fault}")
        conservation(r["splits"], f"{stage}/{fault}")

    # 顾客违约 + 已取餐：50% 餐损 + 配送费全扣 + 骑手拿全额（含金牌加成）
    st, _ = make_order(c, "CANCEL_PICKED_CUSTOMER")
    st, r = c.post("/api/v1/orders/CANCEL_PICKED_CUSTOMER/cancel", {
        "event_id": "EVT_CAN_PC", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:01Z",
    })
    eq(st, 200, "cancel picked/customer")
    sp = r["splits"]
    eq(sp["customer_paid"], "65.45", "50% 餐损 60.45 + 配送费 5.00")
    eq(sp["rider_net"], "6.50", "骑手全额配送收入含金牌加成")
    eq(sp["tax_amount"], "4.45", "50% 留存税额")
    eq(sp["agent_net"], "2.24", "代理按留存净额抽成")
    eq(sp["merchant_net"], "43.68", "商家餐损净得")
    eq(sp["platform_net"], "8.58", "平台轧差")
    conservation(sp, "picked/customer")


def scenario_exclusive_and_jpy(c: Client):
    setup_org(c, "FR", "2")
    st, _ = c.post("/api/v1/rules/publish", {
        "rule_id": "RULE_FR_V1", "country": "FR", "settlement_currency": "EUR",
        "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z",
        "published_at": "2026-01-01T00:00:00Z", "tax_mode": "EXCLUSIVE",
        "default_tax_rate": "0.20", "category_tax_rates": {"FOOD": "0.10"},
        "settlement_delay_days": 1,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                              "platform_rate": "0.10", "agent_rate": "0.05"}],
        "ext_config": {},
    })
    eq(st, 200, "publish FR rule")
    # 价外税：100.00 净额 + 10.00 税 + 5.00 配送 = 115.00
    st, r = c.post("/api/v1/orders/create", {
        "event_id": "EVT_FR_1", "order_id": "FR_1", "country": "FR", "store_id": "S_2",
        "rider_id": "RIDER_FR_1", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "100.00", "qty": 1}],
        "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                             "night_surcharge": "0.00"},
        "customer_paid": "115.00", "ordered_at": "2026-01-05T10:00:00Z",
        "recorded_at": "2026-01-05T10:00:01Z",
    })
    eq(st, 200, "create FR_1")
    st, r = c.post("/api/v1/orders/FR_1/complete", {
        "event_id": "EVT_FR_1_C", "completed_at": "2026-01-05T11:00:00Z",
        "recorded_at": "2026-01-05T11:00:01Z",
    })
    eq(st, 200, "complete FR_1")
    sp = r["splits"]
    eq(sp["tax_amount"], "10.00", "价外税逐行计税")
    eq(sp["platform_net"], "10.00", "平台抽成 10% 且无补贴差")
    eq(sp["agent_net"], "5.00", "代理抽成 5%")
    eq(sp["merchant_net"], "85.00", "商家净额")
    eq(sp["rider_net"], "5.00", "骑手基础费")
    conservation(sp, "FR_1")

    # JPY：0 位小数
    setup_org(c, "JP", "3")
    st, _ = c.post("/api/v1/rules/publish", {
        "rule_id": "RULE_JP_V1", "country": "JP", "settlement_currency": "JPY",
        "currency_decimals": 0, "effective_from": "2026-01-01T00:00:00Z",
        "published_at": "2026-01-01T00:00:00Z", "tax_mode": "INCLUSIVE",
        "default_tax_rate": "0.10", "category_tax_rates": {"FOOD": "0.08"},
        "settlement_delay_days": 2,
        "commission_tiers": [{"min_gmv": "0", "max_gmv": None,
                              "platform_rate": "0.15", "agent_rate": "0.05"}],
        "ext_config": {},
    })
    eq(st, 200, "publish JP rule")
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_JP_1", "order_id": "JP_1", "country": "JP", "store_id": "S_3",
        "rider_id": "RIDER_JP_1", "order_currency": "JPY",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "1080", "qty": 1}],
        "delivery_pricing": {"customer_delivery_fee": "300", "rider_base_fee": "300",
                             "distance_surcharge": "0", "weather_surcharge": "0",
                             "night_surcharge": "0"},
        "customer_paid": "1380", "ordered_at": "2026-01-05T10:00:00Z",
        "recorded_at": "2026-01-05T10:00:01Z",
    })
    eq(st, 200, "create JP_1")
    st, r = c.post("/api/v1/orders/JP_1/complete", {
        "event_id": "EVT_JP_1_C", "completed_at": "2026-01-05T11:00:00Z",
        "recorded_at": "2026-01-05T11:00:01Z",
    })
    eq(st, 200, "complete JP_1")
    sp = r["splits"]
    for key, value in sp.items():
        check("." not in value, f"JPY 金额必须是整数: {key}={value}")
    eq(sp["tax_amount"], "80", "JPY 含税剥离")
    eq(sp["merchant_net"], "800", "JPY 商家净额")
    conservation(sp, "JP_1")


def scenario_out_of_order_and_idempotency(c: Client):
    # complete 先到 → 暂存
    st, r = c.post("/api/v1/orders/OOO_1/complete", {
        "event_id": "EVT_OOO_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-07T12:35:00Z", "recorded_at": "2026-01-07T12:35:02Z",
    })
    check(st in (200, 202), f"乱序 complete 应返回 200/202，实际 {st}")
    eq(r["status"], "PENDING_CREATE", "乱序暂存状态")

    # 重复推送同一事件 → 幂等，不重复暂存
    st, r2 = c.post("/api/v1/orders/OOO_1/complete", {
        "event_id": "EVT_OOO_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-07T12:35:00Z", "recorded_at": "2026-01-07T12:35:02Z",
    })
    eq(r2["duplicate"], True, "重复乱序事件应标记 duplicate")

    # create 后到 → 自动汇合结算
    st, r = make_order(c, "OOO_1", ordered_at="2026-01-07T12:00:00Z")
    eq(st, 200, "create OOO_1")
    eq(r["status"], "COMPLETED", "create 汇合暂存事件后返回最终状态")
    st, exp = c.get("/api/v1/orders/OOO_1/explain", {"X-Actor-Id": "HQ"})
    eq(exp["status"], "COMPLETED", "乱序汇合后应已完单结算")
    eq(exp["net_splits"]["merchant_net"], "87.36", "乱序汇合分账")
    eq(exp["ledger_entries"][0]["occurred_at"], "2026-01-07T12:35:00Z", "分录业务时间取 complete 事件")

    # 多渠道重复推单 → 幂等
    st, r = make_order(c, "OOO_1", event_id="EVT_ORD_OTHER_CHANNEL")
    eq(r["duplicate"], True, "多渠道重复推单应幂等")
    eq(r["status"], "COMPLETED", "重复推单不改变状态")

    # 重复完单 → 幂等且不重复入账
    st, r = c.post("/api/v1/orders/OOO_1/complete", {
        "event_id": "EVT_OOO_C2", "completed_at": "2026-01-07T12:40:00Z",
        "recorded_at": "2026-01-07T12:40:02Z",
    })
    eq(st, 200, "重复完单")
    eq(r["duplicate"], True, "重复完单应标记 duplicate")
    st, exp2 = c.get("/api/v1/orders/OOO_1/explain", {"X-Actor-Id": "HQ"})
    eq(len(exp2["ledger_entries"]), 1, "幂等不得产生第二条分录")

    # 已完单再取消 → 409
    st, r = c.post("/api/v1/orders/OOO_1/cancel", {
        "event_id": "EVT_OOO_CAN", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-07T13:00:00Z", "recorded_at": "2026-01-07T13:00:01Z",
    })
    eq(st, 409, "已完单再取消应 409")


def scenario_permissions(c: Client):
    setup_org(c, "DE", "9")
    st, r = c.get("/api/v1/orgs/M_9/tree", {"X-Actor-Id": "AG_9"})
    eq(st, 200, "上级可看下级")
    st, _ = c.get("/api/v1/orgs/M_9/tree", {"X-Actor-Id": "S_9"})
    eq(st, 403, "下级查上级应 403")
    st, _ = c.get("/api/v1/orgs/M_9/tree", {"X-Actor-Id": "M_1"})
    eq(st, 403, "跨分支应 403")
    st, _ = c.get("/api/v1/orgs/NOPE/tree", {"X-Actor-Id": "HQ"})
    eq(st, 404, "不存在节点应 404")
    st, _ = c.get("/api/v1/accounts/M_9/balance?currency=EUR", {"X-Actor-Id": "S_9"})
    eq(st, 403, "下级查上级余额应 403")
    st, r = c.get("/api/v1/accounts/M_9/balance?currency=EUR", {"X-Actor-Id": "M_9"})
    eq(st, 200, "自身可查余额")
    eq(r["available_balance"], "0.00", "空账户余额")


def scenario_store_status_and_release(c: Client):
    setup_org(c, "DE", "4")
    c.post("/api/v1/rules/publish", {**DE_RULE, "rule_id": "RULE_DE_V4"})
    c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_4", "agent_id": "AG_4", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    # 停业前下单 → 允许；停业后下单 → 409
    st, _ = make_order(c, "S4_BEFORE", store_id="S_4", rider_id="RIDER_4",
                       customer_paid="125.90", ordered_at="2026-01-05T12:00:00Z")
    eq(st, 200, "停业前下单")
    st, _ = c.post("/api/v1/stores/S_4/status", {
        "event_id": "ST_PAUSE", "status": "PAUSED", "reason": "maintenance",
        "effective_from": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:00Z",
    })
    eq(st, 200, "门店暂停")
    st, r = make_order(c, "S4_AFTER", store_id="S_4", rider_id="RIDER_4",
                       customer_paid="125.90", ordered_at="2026-01-11T12:00:00Z")
    eq(st, 409, "暂停门店应拒单")
    # 在途单仍可完单
    st, r = c.post("/api/v1/orders/S4_BEFORE/complete", {
        "event_id": "EVT_S4_C", "completed_at": "2026-01-05T12:35:00Z",
        "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq(st, 200, "在途单仍可完单")
    conservation(r["splits"], "S4_BEFORE")

    # 释放前：pending；释放后：settled
    st, bal = c.get("/api/v1/accounts/M_4/balance?currency=EUR", {"X-Actor-Id": "M_4"})
    eq(bal["pending_balance"], "87.36", "释放前 pending")
    eq(bal["settled_balance"], "0.00", "释放前 settled")
    eq(bal["available_balance"], "0.00", "释放前不可提现")
    # 担保期未满（完单 01-05 + 3 天 = 01-08）时释放应为空操作
    st, rel = c.post("/api/v1/settlements/release", {
        "release_id": "REL_4_EARLY", "country": "DE", "release_until": "2026-01-07T00:00:00Z",
        "recorded_at": "2026-01-07T00:00:01Z",
    })
    eq(rel["released_orders_count"], 0, "担保期未满不应释放")
    st, rel = c.post("/api/v1/settlements/release", {
        "release_id": "REL_4", "country": "DE", "release_until": "2026-01-09T00:00:00Z",
        "recorded_at": "2026-01-09T00:00:01Z",
    })
    eq(st, 200, "release")
    check(rel["released_orders_count"] >= 1, "释放单数应至少包含本场景订单")
    st, bal = c.get("/api/v1/accounts/M_4/balance?currency=EUR", {"X-Actor-Id": "M_4"})
    eq(bal["pending_balance"], "0.00", "释放后 pending")
    eq(bal["settled_balance"], "87.36", "释放后 settled")
    eq(bal["available_balance"], "87.36", "释放后可提现")
    # 重复 release_id 幂等
    st, rel2 = c.post("/api/v1/settlements/release", {
        "release_id": "REL_4", "country": "DE", "release_until": "2026-01-09T00:00:00Z",
        "recorded_at": "2026-01-09T00:00:02Z",
    })
    eq(rel2["released_orders_count"], rel["released_orders_count"], "重复 release_id 应回放首次结果")
    # as_of 回溯：释放前时点仍是 pending
    st, bal = c.get("/api/v1/accounts/M_4/balance?currency=EUR&as_of=2026-01-08T00:00:00Z",
                    {"X-Actor-Id": "M_4"})
    eq(bal["pending_balance"], "87.36", "as_of 回溯 pending")
    eq(bal["settled_balance"], "0.00", "as_of 回溯 settled")
    st, exp = c.get("/api/v1/orders/S4_BEFORE/explain", {"X-Actor-Id": "HQ"})
    eq(exp["funds_stage"], "RELEASED", "释放后 funds_stage")


def scenario_tier_switch(c: Client):
    setup_org(c, "DE", "5")
    c.post("/api/v1/rules/publish", {**DE_RULE, "rule_id": "RULE_DE_V5"})
    c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_5", "agent_id": "AG_5", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    zero_delivery = {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                     "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                     "night_surcharge": "0.00"}
    # A：含税 9630 → 净额 9000（第一档 0.18/0.04）
    st, _ = make_order(c, "TIER_A", store_id="S_5", rider_id="RIDER_5", delivery=zero_delivery,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "9630.00", "qty": 1}],
                       customer_paid="9630.00", ordered_at="2026-01-05T10:00:00Z")
    st, r = c.post("/api/v1/orders/TIER_A/complete", {
        "event_id": "EVT_TA", "completed_at": "2026-01-05T11:00:00Z",
        "recorded_at": "2026-01-05T11:00:01Z",
    })
    eq(r["splits"]["platform_net"], "1620.00", "第一档平台抽成")
    eq(r["splits"]["agent_net"], "360.00", "第一档代理抽成")
    # B：含税 2140 → 净额 2000，累计 11000 跨档 → 第二档 0.14/0.03
    st, _ = make_order(c, "TIER_B", store_id="S_5", rider_id="RIDER_5", delivery=zero_delivery,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "2140.00", "qty": 1}],
                       customer_paid="2140.00", ordered_at="2026-01-05T12:00:00Z")
    st, r = c.post("/api/v1/orders/TIER_B/complete", {
        "event_id": "EVT_TB", "completed_at": "2026-01-05T13:00:00Z",
        "recorded_at": "2026-01-05T13:00:01Z",
    })
    # 第 2 轮起阶梯全面改为超额累进：1000 落一档、1000 落二档
    eq(r["splits"]["platform_net"], "320.00", "超额累进跨档平台抽成 1000*0.18+1000*0.14")
    eq(r["splits"]["agent_net"], "70.00", "超额累进跨档代理抽成 1000*0.04+1000*0.03")
    conservation(r["splits"], "TIER_B")


def scenario_fault_rollback(c: Client):
    setup_org(c, "DE", "6")
    c.post("/api/v1/rules/publish", {**DE_RULE, "rule_id": "RULE_DE_V6"})
    c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_6", "agent_id": "AG_6", "country": "DE", "tier": "GOLD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = make_order(c, "FAULT_1", store_id="S_6", rider_id="RIDER_6")
    eq(st, 200, "create FAULT_1")
    # 中途故障注入：必须 500 且整体回滚
    for header in ({"X-Fault-After-Writes": "1"}, {"X-Fault-Inject": "FAIL_MID_SETTLEMENT"},
                   {"X-Fault-Inject": "FAIL_AFTER_LEDGER"}):
        st, r = c.post("/api/v1/orders/FAULT_1/complete", {
            "event_id": f"EVT_FAULT_{header}", "completed_at": "2026-01-05T12:35:00Z",
            "recorded_at": "2026-01-05T12:35:02Z",
        }, headers=header)
        eq(st, 500, f"故障注入应 500: {header}")
        st, exp = c.get("/api/v1/orders/FAULT_1/explain", {"X-Actor-Id": "HQ"})
        eq(exp["status"], "CREATED", f"故障后订单状态必须回滚: {header}")
        eq(len(exp["ledger_entries"]), 0, f"故障后不得残留分录: {header}")
        st, bal = c.get("/api/v1/accounts/M_6/balance?currency=EUR", {"X-Actor-Id": "M_6"})
        eq(bal["pending_balance"], "0.00", f"故障后不得残留资金池: {header}")
    # 正常重试成功
    st, r = c.post("/api/v1/orders/FAULT_1/complete", {
        "event_id": "EVT_FAULT_OK", "completed_at": "2026-01-05T12:35:00Z",
        "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq(st, 200, "故障后重试应成功")
    eq(r["splits"]["merchant_net"], "87.36", "重试分账正确")


def scenario_invalid_amounts(c: Client):
    st, r = c.post("/api/v1/orders/create", {
        "order_id": "BAD_1", "country": "DE", "store_id": "S_1",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "-1.00", "qty": 1}],
        "delivery_pricing": {}, "customer_paid": "1.00",
        "ordered_at": "2026-01-05T10:00:00Z",
    })
    eq(st, 400, "负金额应 400")
    st, r = c.post("/api/v1/orders/create", {
        "order_id": "BAD_2", "country": "DE", "store_id": "S_1",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "abc", "qty": 1}],
        "delivery_pricing": {}, "customer_paid": "1.00",
        "ordered_at": "2026-01-05T10:00:00Z",
    })
    eq(st, 400, "非数字金额应 400")


def scenario_release_count_and_tax_rounding(c: Client):
    """重置库后验证：释放计数只统计真正转出资金的订单；同品类多行按逐行计税汇总。"""
    st, _ = c.post("/admin/reset")
    eq(st, 200, "admin/reset")
    setup_org(c, "DE", "7")
    c.post("/api/v1/rules/publish", {**DE_RULE, "rule_id": "RULE_DE_V7"})
    c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_7", "agent_id": "AG_7", "country": "DE", "tier": "GOLD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    zero_delivery = {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                     "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                     "night_surcharge": "0.00"}

    # 全额退款取消：没有任何在途资金，funds_stage 直接为 RELEASED
    st, _ = make_order(c, "RC_FULL", store_id="S_7", rider_id="RIDER_7")
    st, r = c.post("/api/v1/orders/RC_FULL/cancel", {
        "event_id": "EVT_RC_FULL", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(r["splits"]["customer_paid"], "0.00", "全额退款")
    st, exp = c.get("/api/v1/orders/RC_FULL/explain", {"X-Actor-Id": "HQ"})
    eq(exp["funds_stage"], "RELEASED", "无在途资金直接视为已释放")
    eq(exp["ledger_entries"][0]["entry_type"], "CANCELLATION", "取消分录类型")

    # 一笔正常完单
    st, _ = make_order(c, "RC_DONE", store_id="S_7", rider_id="RIDER_7")
    st, r = c.post("/api/v1/orders/RC_DONE/complete", {
        "event_id": "EVT_RC_DONE", "completed_at": "2026-01-05T12:35:00Z",
        "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq(st, 200, "complete RC_DONE")

    st, rel = c.post("/api/v1/settlements/release", {
        "release_id": "REL_RC", "country": "DE", "release_until": "2026-01-20T00:00:00Z",
        "recorded_at": "2026-01-20T00:00:01Z",
    })
    eq(rel["released_orders_count"], 1, "只统计真正转出资金的订单")

    # 同品类两行：逐行计税后汇总（若按品类合并计税会得到 1.31）
    st, _ = make_order(c, "RC_TAX", store_id="S_7", rider_id="RIDER_7", delivery=zero_delivery,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "10.05", "qty": 1},
                              {"line_id": "L2", "category": "FOOD", "unit_price": "10.05", "qty": 1}],
                       customer_paid="20.10")
    st, r = c.post("/api/v1/orders/RC_TAX/complete", {
        "event_id": "EVT_RC_TAX", "completed_at": "2026-01-05T13:00:00Z",
        "recorded_at": "2026-01-05T13:00:01Z",
    })
    eq(r["splits"]["tax_amount"], "1.32", "逐行计税后汇总")
    eq(r["splits"]["merchant_net"], "14.65", "多行同品类商家净额")
    conservation(r["splits"], "RC_TAX")




# ================================================================== 第 2 轮场景
R2_RULE = {
    "rule_id": "RULE_R2", "country": "DE", "settlement_currency": "EUR",
    "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
    "published_at": "2026-01-01T00:00:00Z", "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
    "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
    "settlement_delay_days": 3,
    "commission_tiers": [
        {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
        {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
    ],
    "annual_rebate_tiers": [], "ext_config": {},
}
ZERO_DELIVERY = {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                 "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}


def _r2_setup(c: Client, suffix="1", rider_tier="STANDARD"):
    c.post("/admin/reset")
    setup_org(c, "DE", suffix)
    c.post("/api/v1/riders/upsert", {
        "rider_id": f"RIDER_{suffix}", "agent_id": f"AG_{suffix}", "country": "DE",
        "tier": rider_tier, "effective_from": "2026-01-01T00:00:00Z",
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = c.post("/api/v1/rules/publish", {**R2_RULE, "rule_id": f"RULE_R2_{suffix}"})
    eq(st, 200, "publish R2 rule")
    return f"S_{suffix}", f"RIDER_{suffix}", f"M_{suffix}", f"AG_{suffix}"


def _order_net(c: Client, order_id: str) -> dict:
    """把某单全部分录按当事方求和，得到该单当前五方净额。"""
    st, exp = c.get(f"/api/v1/orders/{order_id}/explain", {"X-Actor-Id": "HQ"})
    eq(st, 200, f"explain {order_id}")
    totals = {k: Decimal("0") for k in
              ("merchant_delta", "platform_delta", "agent_delta", "rider_delta",
               "tax_delta", "customer_cash_delta")}
    for entry in exp["ledger_entries"]:
        for key in totals:
            totals[key] += Decimal(entry[key])
    return totals


def scenario_campaign_budget_and_coupons(c: Client):
    store, rider, merchant, _agent = _r2_setup(c, "1")
    st, _ = c.post("/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_R2", "country": "DE", "currency": "EUR", "budget_cap": "100.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "campaigns/upsert")
    st, _ = c.post("/api/v1/coupons/bind", {
        "coupon_id": "CPN_R2", "campaign_id": "CAMP_R2", "discount_amount": "10.00",
        "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "coupons/bind")

    st, _ = make_order(c, "CP_1", store_id=store, rider_id=rider, customer_paid="102.00",
                       coupons=[{"coupon_id": "CPN_R2"}],
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}])
    eq(st, 200, "create with bound coupon")
    st, camp = c.get("/api/v1/campaigns/CAMP_R2")
    eq(camp["budget_used"], "7.00", "平台 6.00 + 代理 1.00 计入预算消耗")
    eq(camp["budget_remaining"], "93.00", "剩余预算")
    eq(camp["orders_count"], 1, "活动订单数")

    # 同一张单次券重复核销 → 409
    st, _ = make_order(c, "CP_2", store_id=store, rider_id=rider, customer_paid="102.00",
                       coupons=[{"coupon_id": "CPN_R2"}],
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}])
    eq(st, 409, "券重复核销应 409")

    # 预算不足 → 当场拒单，绝不透支（剩余 93.00，本单需平台 120 + 代理 20 = 140）
    st, _ = make_order(c, "CP_3", store_id=store, rider_id=rider, customer_paid="300.00",
                       delivery=ZERO_DELIVERY,
                       coupons=[{"coupon_id": None, "campaign_id": "CAMP_R2",
                                 "discount_amount": "200.00", "platform_ratio": "0.60",
                                 "agent_ratio": "0.10", "merchant_ratio": "0.30"}],
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "500.00", "qty": 1}])
    eq(st, 409, "活动预算不足应 409")
    st, camp = c.get("/api/v1/campaigns/CAMP_R2")
    eq(camp["budget_used"], "7.00", "拒单不得扣减预算")

    # 全额无责取消 → 券退回可用、预算退还
    st, _ = c.post("/api/v1/orders/CP_1/cancel", {
        "event_id": "EVT_CP1_CAN", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z",
    })
    eq(st, 200, "cancel CP_1")
    st, camp = c.get("/api/v1/campaigns/CAMP_R2")
    eq(camp["budget_used"], "0.00", "全额无责取消应退还活动预算")
    eq(camp["orders_count"], 0, "全额无责取消应回退订单计数")
    st, _ = make_order(c, "CP_4", store_id=store, rider_id=rider, customer_paid="102.00",
                       coupons=[{"coupon_id": "CPN_R2"}],
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}])
    eq(st, 200, "券退回后应可再次核销")

    # 过期券 → 409
    c.post("/api/v1/coupons/bind", {
        "coupon_id": "CPN_OLD", "campaign_id": "CAMP_R2", "discount_amount": "5.00",
        "user_id": "U2", "expires_at": "2026-01-02T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = make_order(c, "CP_5", store_id=store, rider_id=rider, customer_paid="107.00",
                       coupons=[{"coupon_id": "CPN_OLD"}],
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}])
    eq(st, 409, "过期券应 409")


def scenario_coupon_tax_and_commission_base(c: Client):
    store, rider, _merchant, _agent = _r2_setup(c, "2")
    c.post("/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_TAX", "country": "DE", "currency": "EUR", "budget_cap": "500.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    lines = [{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1},
             {"line_id": "L2", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1}]
    st, _ = make_order(c, "TAX_1", store_id=store, rider_id=rider, lines=lines,
                       delivery={"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                                 "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                 "night_surcharge": "0.00"},
                       customer_paid="113.90",
                       coupons=[{"coupon_id": None, "campaign_id": "CAMP_TAX",
                                 "discount_amount": "10.00", "platform_ratio": "0.60",
                                 "agent_ratio": "0.10", "merchant_ratio": "0.30"}])
    eq(st, 200, "create TAX_1")
    st, r = c.post("/api/v1/orders/TAX_1/complete", {
        "event_id": "EVT_TAX_1", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(st, 200, "complete TAX_1")
    sp = r["splits"]
    eq(sp["tax_amount"], "8.67", "商家自担折扣压低税基后的税额")
    eq(sp["merchant_net"], "83.64", "抽成基数已扣商家自担券")
    eq(sp["agent_net"], "3.29", "代理佣金 4.29 减其出资券 1.00")
    eq(sp["platform_net"], "13.30", "平台佣金 19.30 减其出资券 6.00")
    eq(sp["customer_paid"], "113.90", "顾客实付已扣券")
    conservation(sp, "TAX_1")


def scenario_contract_override_priority(c: Client):
    store, rider, merchant, _agent = _r2_setup(c, "3")
    # 商家协议 0.15/0.03，门店协议 0.10/0.02 → 门店优先
    c.post("/api/v1/contracts/override", {
        "contract_id": "CTR_M", "target_id": merchant, "target_type": "MERCHANT",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                              "platform_rate": "0.15", "agent_rate": "0.03"}],
        "settlement_delay_days": 2, "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = make_order(c, "CTR_1", store_id=store, rider_id=rider, delivery=ZERO_DELIVERY,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
                       customer_paid="107.00")
    st, r = c.post("/api/v1/orders/CTR_1/complete", {
        "event_id": "EVT_CTR_1", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(r["splits"]["platform_net"], "15.00", "商家协议覆盖国家规则")
    eq(r["splits"]["agent_net"], "3.00", "商家协议代理费率")

    c.post("/api/v1/contracts/override", {
        "contract_id": "CTR_S", "target_id": store, "target_type": "STORE",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                              "platform_rate": "0.10", "agent_rate": "0.02"}],
        "settlement_delay_days": 1, "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = make_order(c, "CTR_2", store_id=store, rider_id=rider, delivery=ZERO_DELIVERY,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
                       customer_paid="107.00")
    st, r = c.post("/api/v1/orders/CTR_2/complete", {
        "event_id": "EVT_CTR_2", "completed_at": "2026-01-05T13:00:00Z",
        "recorded_at": "2026-01-05T13:00:01Z",
    })
    eq(r["splits"]["platform_net"], "10.00", "门店协议优先于商家协议")
    eq(r["splits"]["agent_net"], "2.00", "门店协议代理费率")


def scenario_refund_matrix(c: Client):
    store, rider, merchant, agent = _r2_setup(c, "4")
    # 基础单：FOOD 107.00 含税 7%，配送 5.00，STANDARD 骑手
    base_lines = [{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}]
    delivery = {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}

    # --- 多次部分退款，累计退满 100% 后五方精确归零 ---
    st, _ = make_order(c, "RF_FULL", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=delivery, customer_paid="112.00")
    st, r = c.post("/api/v1/orders/RF_FULL/complete", {
        "event_id": "EVT_RF_FULL", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(r["splits"]["merchant_net"], "78.00", "完单商家净额")
    for i, (goods, delivery_refund) in enumerate([("40.00", "0.00"), ("67.00", "5.00")], start=1):
        st, r = c.post("/api/v1/orders/RF_FULL/refunds", {
            "event_id": f"EVT_RF_{i}", "refund_id": f"RF_FULL_{i}", "reason": "ORDER_ABORTED",
            "line_refunds": [{"line_id": "L1", "refund_amount": goods}],
            "refund_delivery_amount": delivery_refund,
            "total_refund_to_customer": str(Decimal(goods) + Decimal(delivery_refund)),
            "refunded_at": f"2026-01-1{i}T10:00:00Z", "recorded_at": f"2026-01-1{i}T10:00:01Z",
        })
        eq(st, 200, f"refund {i}")
        eq(r["status"], "APPLIED", "退款落账")
    totals = _order_net(c, "RF_FULL")
    for key, value in totals.items():
        eq(str(value), "0.00", f"累计退满 100% 后 {key} 必须精确归零")
    st, rl = c.get("/api/v1/orders/RF_FULL/refunds")
    eq(rl["refund_count"], 2, "退款条数")
    eq(rl["refunded_total"], "112.00", "累计退款额")

    # 超退 → 409
    st, _ = c.post("/api/v1/orders/RF_FULL/refunds", {
        "event_id": "EVT_RF_OVER", "refund_id": "RF_OVER", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "1.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "1.00",
        "refunded_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:01Z",
    })
    eq(st, 409, "超退应 409")

    # --- 商家责任：骑手一分不扣，退还的运费由商家承担 ---
    st, _ = make_order(c, "RF_MERCHANT", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=delivery, customer_paid="112.00")
    c.post("/api/v1/orders/RF_MERCHANT/complete", {
        "event_id": "EVT_RF_M", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/RF_MERCHANT/refunds", {
        "event_id": "EVT_RF_M1", "refund_id": "RF_M_1", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "5.00", "total_refund_to_customer": "112.00",
        "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
    })
    eq(st, 200, "merchant-fault refund")
    totals = _order_net(c, "RF_MERCHANT")
    eq(str(totals["rider_delta"]), "5.00", "商家责任退款骑手收入一分不扣")
    eq(str(totals["merchant_delta"]), "-5.00", "退还的运费由责任商家承担")
    eq(str(totals["customer_cash_delta"]), "0.00", "顾客全额退款")

    # --- 显式指定退税额：采信外部税额，差额由商家吸收 ---
    st, _ = make_order(c, "RF_TAX", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=ZERO_DELIVERY, customer_paid="107.00")
    c.post("/api/v1/orders/RF_TAX/complete", {
        "event_id": "EVT_RF_T", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/RF_TAX/refunds", {
        "event_id": "EVT_RF_T1", "refund_id": "RF_T_1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "0.00", "refund_tax_amount": "5.00",
        "total_refund_to_customer": "107.00",
        "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
    })
    eq(st, 200, "显式退税额退款")
    totals = _order_net(c, "RF_TAX")
    eq(str(totals["tax_delta"]), "2.00", "采信外部退税额 5.00，剩余税额 2.00")
    eq(str(totals["merchant_delta"]), "-2.00", "税额差额由商家吸收")
    eq(str(totals["customer_cash_delta"]), "0.00", "顾客全额退款")

    # --- 平台关怀：全部由平台承担，税与商家收入不变 ---
    st, _ = make_order(c, "RF_GOODWILL", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=delivery, customer_paid="112.00")
    c.post("/api/v1/orders/RF_GOODWILL/complete", {
        "event_id": "EVT_RF_G", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/RF_GOODWILL/refunds", {
        "event_id": "EVT_RF_G1", "refund_id": "RF_G_1", "reason": "GOODWILL",
        "total_refund_to_customer": "20.00", "refund_delivery_amount": "0.00",
        "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
    })
    eq(st, 200, "goodwill refund")
    totals = _order_net(c, "RF_GOODWILL")
    eq(str(totals["merchant_delta"]), "78.00", "关怀赔付不动商家收入")
    eq(str(totals["tax_delta"]), "7.00", "关怀赔付不动税款")
    eq(str(totals["platform_delta"]), "-2.00", "关怀赔付由平台全额承担")
    eq(str(totals["customer_cash_delta"]), "92.00", "顾客实得退款")


def scenario_staged_refund_and_adjustment(c: Client):
    store, rider, _merchant, _agent = _r2_setup(c, "5")
    base_lines = [{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}]
    # 退款早于建单到达 → 暂存
    st, r = c.post("/api/v1/orders/STG_1/refunds", {
        "event_id": "EVT_STG_R", "refund_id": "STG_R1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "107.00",
        "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
    })
    eq(st, 202, "退款早于建单应暂存")
    eq(r["status"], "PENDING_ORDER", "暂存状态")
    st, _ = make_order(c, "STG_1", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=ZERO_DELIVERY, customer_paid="107.00")
    eq(st, 200, "create STG_1")
    st, r = c.post("/api/v1/orders/STG_1/complete", {
        "event_id": "EVT_STG_C", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(st, 200, "complete STG_1")
    totals = _order_net(c, "STG_1")
    eq(str(totals["merchant_delta"]), "0.00", "暂存退款应在完单后自动回冲")

    # 追加骑手补贴：平台与代理共担，五方和为 0
    st, _ = make_order(c, "ADJ_1", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=ZERO_DELIVERY, customer_paid="107.00")
    c.post("/api/v1/orders/ADJ_1/complete", {
        "event_id": "EVT_ADJ_C", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    st, r = c.post("/api/v1/orders/ADJ_1/adjust-delivery", {
        "adjustment_id": "ADJ_R2", "extra_rider_payout": "4.00",
        "platform_share_ratio": "0.75", "agent_share_ratio": "0.25", "reason": "blizzard",
        "occurred_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    eq(st, 200, "adjust-delivery")
    totals = _order_net(c, "ADJ_1")
    eq(str(totals["rider_delta"]), "4.00", "骑手追加补贴到账")
    eq(str(totals["platform_delta"]), "15.00", "平台净额 = 抽成 18.00 - 承担补贴 3.00")
    eq(str(totals["agent_delta"]), "3.00", "代理净额 = 抽成 4.00 - 承担补贴 1.00")
    eq(str(totals["customer_cash_delta"]), "107.00", "不动顾客实付")
    eq(str(totals["merchant_delta"]), "78.00", "不动商家货款")


def scenario_dispute_vas_debt(c: Client):
    store, rider, merchant, agent = _r2_setup(c, "6")
    base_lines = [{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1}]
    st, _ = make_order(c, "DP_1", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=ZERO_DELIVERY, customer_paid="107.00")
    c.post("/api/v1/orders/DP_1/complete", {
        "event_id": "EVT_DP_C", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    c.post("/api/v1/settlements/release", {
        "release_id": "REL_DP", "country": "DE", "release_until": "2026-01-20T00:00:00Z",
        "recorded_at": "2026-01-20T00:00:01Z",
    })
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["available_balance"], "78.00", "释放后可提现")

    # 立案冻结 → 可用余额减少
    st, r = c.post("/api/v1/disputes/open", {
        "dispute_id": "DP_A", "order_id": "DP_1", "merchant_id": merchant,
        "freeze_amount": "40.00", "currency": "EUR", "reason": "claim",
        "opened_at": "2026-01-13T09:00:00Z", "recorded_at": "2026-01-13T09:00:02Z",
    })
    eq(st, 200, "disputes/open")
    eq(r["frozen_amount"], "40.00", "冻结金额")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["frozen_balance"], "40.00", "冻结入池")
    eq(bal["available_balance"], "38.00", "冻结后可用余额减少")

    # DISMISS → 全额解冻
    st, r = c.post("/api/v1/disputes/DP_A/resolve", {
        "event_id": "EVT_DP_A", "verdict": "DISMISS", "penalty_total": "0.00",
        "merchant_penalty_ratio": "1.00", "occurred_at": "2026-01-15T10:00:00Z",
        "recorded_at": "2026-01-15T10:00:02Z",
    })
    eq(r["status"], "RESOLVED", "结案")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["frozen_balance"], "0.00", "撤案解冻")
    eq(bal["available_balance"], "78.00", "解冻后可用恢复")

    # SPLIT_LIABILITY → 商家 80% / 代理 20%，进总账
    c.post("/api/v1/disputes/open", {
        "dispute_id": "DP_B", "order_id": "DP_1", "merchant_id": merchant,
        "freeze_amount": "10.00", "currency": "EUR", "reason": "claim2",
        "opened_at": "2026-01-16T09:00:00Z", "recorded_at": "2026-01-16T09:00:02Z",
    })
    st, r = c.post("/api/v1/disputes/DP_B/resolve", {
        "event_id": "EVT_DP_B", "verdict": "SPLIT_LIABILITY", "penalty_total": "30.00",
        "merchant_penalty_ratio": "0.80", "occurred_at": "2026-01-17T10:00:00Z",
        "recorded_at": "2026-01-17T10:00:02Z",
    })
    eq(r["verdict"], "SPLIT_LIABILITY", "共担结案")
    st, d = c.get("/api/v1/disputes/DP_B")
    eq(d["frozen_amount"], "0.00", "结案解除冻结")
    eq(d["penalty_total"], "30.00", "罚没总额")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["available_balance"], "54.00", "商家承担 24.00 罚没")
    st, bal = c.get(f"/api/v1/accounts/{agent}/balance?currency=EUR", {"X-Actor-Id": agent})
    eq(bal["debt_balance"], "2.00", "代理承担 6.00：先冲已结算 4.00，余 2.00 转欠款")
    eq(bal["available_balance"], "0.00", "欠款时可用余额不可为负")

    # 增值服务费：商家余额不足的部分转穿仓欠款
    st, r = c.post("/api/v1/value-added/charge", {
        "charge_id": "VAS_R2", "merchant_id": merchant, "country": "DE", "currency": "EUR",
        "service_type": "AD_BOOST", "amount_ex_tax": "100.00", "tax_rate": "0.19",
        "occurred_at": "2026-01-18T00:00:00Z", "recorded_at": "2026-01-18T00:00:02Z",
    })
    eq(r["total_charged"], "119.00", "含税扣费总额")
    eq(r["debt_incurred"], "65.00", "扣穿部分转欠款")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["debt_balance"], "65.00", "穿仓欠款入池")
    eq(bal["available_balance"], "0.00", "欠款时可用余额不可为负")

    # 欠款追偿：提前结转在途款并冲抵
    st, _ = make_order(c, "DP_2", store_id=store, rider_id=rider, lines=base_lines,
                       delivery=ZERO_DELIVERY, customer_paid="107.00",
                       ordered_at="2026-01-19T10:00:00Z")
    c.post("/api/v1/orders/DP_2/complete", {
        "event_id": "EVT_DP2_C", "completed_at": "2026-01-19T12:00:00Z",
        "recorded_at": "2026-01-19T12:00:01Z",
    })
    st, r = c.post("/api/v1/debt/clawback", {
        "clawback_id": "CB_R2", "merchant_id": merchant, "currency": "EUR",
        "recorded_at": "2026-01-25T00:00:00Z",
    })
    eq(st, 200, "debt/clawback")
    eq(r["recovered_amount"], "65.00", "追回全部欠款")
    eq(r["remaining_debt"], "0.00", "欠款清零")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    eq(bal["debt_balance"], "0.00", "欠款清零")
    eq(bal["available_balance"], "13.00", "填平欠款后余款恢复可用")


def scenario_bracket_clawback(c: Client):
    """月初大单跨档 → 后续订单享低档 → 大单退款跌回门槛 → 月度清算回补。"""
    store, rider, merchant, _agent = _r2_setup(c, "7")
    # A：含税 10700 → 净额 10000，恰好跨过 10000 阶梯线
    st, _ = make_order(c, "BRK_A", store_id=store, rider_id=rider, delivery=ZERO_DELIVERY,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "10700.00", "qty": 1}],
                       customer_paid="10700.00", ordered_at="2026-01-02T10:00:00Z")
    st, r = c.post("/api/v1/orders/BRK_A/complete", {
        "event_id": "EVT_BRK_A", "completed_at": "2026-01-02T12:00:00Z",
        "recorded_at": "2026-01-02T12:00:01Z",
    })
    eq(r["splits"]["platform_net"], "1800.00", "大单按一档计费")
    # B：净额 1000，此时累计已过线 → 全部按二档
    st, _ = make_order(c, "BRK_B", store_id=store, rider_id=rider, delivery=ZERO_DELIVERY,
                       lines=[{"line_id": "L1", "category": "FOOD", "unit_price": "1070.00", "qty": 1}],
                       customer_paid="1070.00", ordered_at="2026-01-03T10:00:00Z")
    st, r = c.post("/api/v1/orders/BRK_B/complete", {
        "event_id": "EVT_BRK_B", "completed_at": "2026-01-03T12:00:00Z",
        "recorded_at": "2026-01-03T12:00:01Z",
    })
    eq(r["splits"]["platform_net"], "140.00", "跨档后按二档实时计费")

    # 尚无退款时月度清算不应产生任何回补（逐单重算与已收佣金完全一致）
    st, pre = c.post("/api/v1/periods/settle-brackets", {
        "settlement_id": "SB_PRE", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-20T23:59:00Z", "recorded_at": "2026-01-20T23:59:05Z",
    })
    eq(pre["adjusted_merchants_count"], 0, "无退款月份不应产生回补噪声")

    # 月底大单全额退款 → 全月真实有效净成交额跌回 1000
    st, _ = c.post("/api/v1/orders/BRK_A/refunds", {
        "event_id": "EVT_BRK_R", "refund_id": "BRK_R1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "10700.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "10700.00",
        "refunded_at": "2026-01-30T10:00:00Z", "recorded_at": "2026-01-30T10:00:01Z",
    })
    eq(st, 200, "大单全额退款")

    st, r = c.post("/api/v1/periods/settle-brackets", {
        "settlement_id": "SB_R2", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z",
    })
    eq(st, 200, "settle-brackets")
    eq(r["adjusted_merchants_count"], 1, "应回补 1 个商家")
    adj = r["adjustments"][0]
    eq(adj["merchant_id"], merchant, "回补对象")
    eq(adj["delta_platform_net"], "40.00", "平台应补收 180-140")
    eq(adj["delta_agent_net"], "10.00", "代理应补收 40-30")
    eq(adj["delta_merchant_net"], "-50.00", "商家三方差额之和严格为 0")
    st, r2 = c.post("/api/v1/periods/settle-brackets", {
        "settlement_id": "SB_R2", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:06Z",
    })
    eq(r2["adjustments"], r["adjustments"], "同一 settlement_id 幂等")


def scenario_reports(c: Client):
    store, rider, merchant, agent = _r2_setup(c, "8")
    lines = [{"line_id": "L1", "category": "FOOD", "unit_price": "107.00", "qty": 1},
             {"line_id": "L2", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1}]
    delivery = {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}
    st, _ = make_order(c, "RP_1", store_id=store, rider_id=rider, lines=lines,
                       delivery=delivery, customer_paid="123.90")
    st, r = c.post("/api/v1/orders/RP_1/complete", {
        "event_id": "EVT_RP_1", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    eq(st, 200, "complete RP_1")
    st, ledger_r = c.get(f"/api/v1/orgs/{merchant}/ledger", {"X-Actor-Id": merchant})
    eq(st, 200, "orgs/ledger")
    eq(ledger_r["entry_count"], 1, "账本条目数")
    totals = ledger_r["totals_by_currency"]["EUR"]
    eq(totals["merchant_delta"], r["splits"]["merchant_net"], "组织账本商家合计")
    eq(totals["customer_cash_delta"], "123.90", "组织账本顾客现金合计")
    st, _ = c.get(f"/api/v1/orgs/{merchant}/ledger", {"X-Actor-Id": store})
    eq(st, 403, "下级查上级账本应 403")

    st, stmt = c.get(f"/api/v1/riders/{rider}/statement?currency=EUR", {"X-Actor-Id": rider})
    eq(st, 200, "riders/statement")
    eq(stmt["total_earned"], "5.00", "骑手总收入")
    eq(stmt["completed_orders_count"], 1, "完单数")
    st, _ = c.get(f"/api/v1/riders/{rider}/statement?currency=EUR", {"X-Actor-Id": "M_1"})
    eq(st, 403, "跨分支查骑手对账单应 403")

    st, inv = c.get(f"/api/v1/merchants/{merchant}/invoices/preview?period=2026-01&currency=EUR",
                     {"X-Actor-Id": merchant})
    eq(st, 200, "invoices/preview")
    eq(inv["gross_customer_paid"], "123.90", "税票顾客实付")
    eq(inv["total_tax"], "8.90", "税票总税额")
    eq(inv["tax_by_category"], {"FOOD": "7.00", "BEVERAGE": "1.90"}, "分类税额")
    eq(inv["net_merchant_revenue"], r["splits"]["merchant_net"], "税票商家净收入")


def scenario_online_migration_from_round1(c: Client):
    """第 2 轮代码直接挂载第 1 轮老库：只补表补列，老订单必须原样可读、可退款。

    这里刻意用 migrations._V1 建出一个「只有第 1 轮表结构、没有第 2 轮表与补列」的库，
    模拟官方终局压测中 R1 → R2 同一个 SQLite 文件的在线升级。
    """
    import sqlite3
    import migrations as mig_module

    tmp = tempfile.mkdtemp(prefix="gs_mig_")
    db_file = Path(tmp) / "round1.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
        for sql in mig_module._V1:
            conn.execute(sql)
        conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '1')")

        for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"),
                                ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1")]:
            conn.execute(
                """INSERT INTO org_nodes (node_id, node_type, parent_id, country, effective_from,
                   recorded_at, metadata, change_id) VALUES (?, ?, ?, 'DE', ?, ?, '{}', ?)""",
                (nid, ntype, pid, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", f"C_{nid}"),
            )
        conn.execute(
            """INSERT INTO riders (rider_id, agent_id, country, tier, effective_from, recorded_at)
               VALUES ('R_1', 'AG_1', 'DE', 'STANDARD', ?, ?)""",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            """INSERT INTO rules (rule_id, country, settlement_currency, currency_decimals,
               effective_from, effective_to, published_at, tax_mode, default_tax_rate,
               category_tax_rates, settlement_delay_days, commission_tiers, annual_rebate_tiers,
               ext_config) VALUES ('RULE_DE_1','DE','EUR',2,?,NULL,?,'INCLUSIVE','0.19',
               '{"FOOD":"0.07"}',3,
               '[{"min_gmv":"0.00","max_gmv":null,"platform_rate":"0.18","agent_rate":"0.04"}]',
               '[]','{}')""",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            """INSERT INTO orders (order_id, event_id, channel, country, store_id, rider_id,
               order_currency, settlement_currency, fx_rate, customer_paid, order_customer_paid,
               lines_json, coupons_json, delivery_json, tax_charged, ordered_at, recorded_at,
               status, rule_id, merchant_id, agent_id, rider_agent_id, goods_gross, goods_net,
               tax_amount, delivery_fee, tax_breakdown_json, splits_json, detail_json, period,
               occurred_at, settled_recorded_at, funds_stage, due_date)
               VALUES ('OLD_1','EO_OLD','APP','DE','S_1','R_1','EUR','EUR','1','112.00','112.00',
               '[{"line_id":"L1","sku":"B1","category":"FOOD","unit_price":"107.00","qty":1}]',
               '[]',
               '{"customer_delivery_fee":"5.00","rider_base_fee":"5.00","distance_surcharge":"0.00",
                 "weather_surcharge":"0.00","night_surcharge":"0.00"}',
               NULL,'2026-01-05T10:00:00Z','2026-01-05T10:00:01Z','COMPLETED','RULE_DE_1',
               'M_1','AG_1','AG_1','107.00','100.00','7.00','5.00','{"FOOD":"7.00"}',
               '{"customer_paid":"112.00","merchant_net":"78.00","platform_net":"18.00",
                 "agent_net":"4.00","rider_net":"5.00","tax_amount":"7.00"}',
               '{}','2026-01','2026-01-05T10:30:00Z','2026-01-05T10:30:01Z','PENDING',
               '2026-01-08T10:30:00Z')"""
        )
        conn.execute(
            """INSERT INTO ledger_entries (entry_id, order_id, entry_type, period, currency,
               merchant_id, agent_id, rider_id, merchant_delta, platform_delta, agent_delta,
               rider_delta, tax_delta, customer_cash_delta, occurred_at, recorded_at, explanation)
               VALUES ('LE_0001','OLD_1','SETTLEMENT','2026-01','EUR','M_1','AG_1','R_1',
               '78.00','18.00','4.00','5.00','7.00','112.00','2026-01-05T10:30:00Z',
               '2026-01-05T10:30:01Z','Order completion settlement')"""
        )
        for entity, amount in (("M_1", "78.00"), ("AG_1", "4.00"), ("R_1", "5.00")):
            conn.execute(
                """INSERT INTO accounts (entity_id, currency, pending_balance, updated_at)
                   VALUES (?, 'EUR', ?, '2026-01-05T10:30:01Z')""",
                (entity, amount),
            )
            conn.execute(
                """INSERT INTO pending_allocations (order_id, entity_id, currency, amount, released,
                   created_at) VALUES ('OLD_1', ?, 'EUR', ?, 0, '2026-01-05T10:30:01Z')""",
                (entity, amount),
            )
            conn.execute(
                """INSERT INTO account_movements (entity_id, currency, pool, delta, order_id,
                   entry_id, occurred_at, recorded_at)
                   VALUES (?, 'EUR', 'PENDING', ?, 'OLD_1', 'LE_0001',
                   '2026-01-05T10:30:00Z', '2026-01-05T10:30:01Z')""",
                (entity, amount),
            )
        conn.execute(
            """INSERT INTO merchant_gmv (merchant_id, period, currency, gmv, updated_at)
               VALUES ('M_1', '2026-01', 'EUR', '100.00', '2026-01-05T10:30:01Z')"""
        )
        conn.commit()
    finally:
        conn.close()

    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db_file)],
        cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        old = Client(base)
        ready = False
        for _ in range(40):
            try:
                st, h = old.get("/health")
                if st == 200 and h.get("status") == "ok":
                    ready = True
                    break
            except Exception:
                time.sleep(0.15)
        check(ready, "R2 代码应能在 R1 老库上正常启动（在线迁移不得失败）")

        # 老订单原样可读
        st, exp = old.get("/api/v1/orders/OLD_1/explain", {"X-Actor-Id": "HQ"})
        eq(st, 200, "老订单 explain")
        eq(exp["status"], "COMPLETED", "老订单状态未被破坏")
        eq(exp["net_splits"]["merchant_net"], "78.00", "老订单分账未被破坏")
        eq(exp["funds_stage"], "PENDING", "老订单在途状态未被破坏")

        # 老订单可用第 2 轮新接口退款
        st, r = old.post("/api/v1/orders/OLD_1/refunds", {
            "event_id": "EVT_OLD_R", "refund_id": "OLD_R1", "reason": "ORDER_ABORTED",
            "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
            "refund_delivery_amount": "5.00", "total_refund_to_customer": "112.00",
            "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
        })
        eq(st, 200, "老订单应可发起售后退款")
        eq(r["status"], "APPLIED", "老订单退款落账")

        st, exp = old.get("/api/v1/orders/OLD_1/explain", {"X-Actor-Id": "HQ"})
        totals = {k: Decimal("0") for k in
                  ("merchant_delta", "platform_delta", "agent_delta", "rider_delta",
                   "tax_delta", "customer_cash_delta")}
        for entry in exp["ledger_entries"]:
            for key in totals:
                totals[key] += Decimal(entry[key])
        for key, value in totals.items():
            eq(str(value), "0.00", f"老订单全额退款后 {key} 必须精确归零")

        st, bal = old.get("/api/v1/accounts/M_1/balance?currency=EUR", {"X-Actor-Id": "M_1"})
        eq(bal["pending_balance"], "0.00", "老单在途款应被退款冲平")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except Exception:
            proc.kill()


# ================================================================== 第 3 轮场景
def _r3_setup(c: Client, suffix="1", delay_days=1):
    c.post("/admin/reset")
    for nid, ntype, pid in [("HQ", "HQ", None), (f"AG_{suffix}", "AGENT", "HQ"),
                            (f"M_{suffix}", "MERCHANT", f"AG_{suffix}"),
                            (f"M2_{suffix}", "MERCHANT", f"AG_{suffix}"),
                            (f"S_{suffix}", "STORE", f"M_{suffix}")]:
        c.post("/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
    c.post("/api/v1/riders/upsert", {
        "rider_id": f"RIDER_{suffix}", "agent_id": f"AG_{suffix}", "country": "DE",
        "tier": "STANDARD", "effective_from": "2026-01-01T00:00:00Z",
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    c.post("/api/v1/rules/publish", {
        **R2_RULE, "rule_id": f"RULE_R3_{suffix}", "settlement_delay_days": delay_days,
        "annual_rebate_tiers": [{"min_annual_gmv": "100.00", "rebate_rate": "0.02"}],
    })
    return f"S_{suffix}", f"RIDER_{suffix}", f"M_{suffix}", f"AG_{suffix}", f"M2_{suffix}"


def _settle(c: Client, order_id: str, store: str, rider: str, amount="107.00", at="2026-01-05"):
    lines = [{"line_id": "L1", "category": "FOOD", "unit_price": amount, "qty": 1}]
    st, _ = make_order(c, order_id, store_id=store, rider_id=rider, lines=lines,
                       delivery=ZERO_DELIVERY, customer_paid=amount,
                       ordered_at=f"{at}T10:00:00Z")
    eq(st, 200, f"create {order_id}")
    st, r = c.post(f"/api/v1/orders/{order_id}/complete", {
        "event_id": f"EVT_{order_id}", "completed_at": f"{at}T12:00:00Z",
        "recorded_at": f"{at}T12:00:01Z",
    })
    eq(st, 200, f"complete {order_id}")
    return r


def scenario_fx_and_cross_currency(c: Client):
    store, rider, _m, _ag, _m2 = _r3_setup(c, "1")
    st, _ = c.post("/api/v1/fx-rates/upsert", {
        "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
        "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "fx-rates/upsert")
    st, q = c.get("/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")
    eq(st, 200, "fx-rates/quote")
    eq(q["rate"], "1.1000", "中间牌价")
    eq(q["effective_rate_after_spread"], "1.0945", "扣 50bps 点差后的提现牌价")
    st, _ = c.get("/api/v1/fx-rates/quote?base=EUR&quote=JPY&date=2026-01-15")
    eq(st, 404, "未配置货币对应 404")

    # 跨境订单：未传 fx_rate 时自动锁定不晚于下单日的最新中间牌价（USD → EUR）
    st, _ = c.post("/api/v1/fx-rates/upsert", {
        "base_currency": "USD", "quote_currency": "EUR", "rate": "0.9000", "spread_bps": 0,
        "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, r = c.post("/api/v1/orders/create", {
        "event_id": "EVT_FX_1", "order_id": "FX_1", "country": "DE", "store_id": store,
        "rider_id": rider, "order_currency": "USD",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "110.00", "qty": 1}],
        "delivery_pricing": ZERO_DELIVERY, "customer_paid": "110.00", "fx_rate": None,
        "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z",
    })
    eq(st, 200, "跨境订单建单")
    st, exp = c.get("/api/v1/orders/FX_1/explain", {"X-Actor-Id": "HQ"})
    eq(exp["fx_rate_used"], "0.9000", "自动锁定中间牌价")
    eq(exp["settlement_currency"], "EUR", "结算币种")

    # 无牌价 → 拒单
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_FX_2", "order_id": "FX_2", "country": "DE", "store_id": store,
        "rider_id": rider, "order_currency": "JPY",
        "lines": [{"line_id": "L1", "category": "FOOD", "unit_price": "1000", "qty": 1}],
        "delivery_pricing": ZERO_DELIVERY, "customer_paid": "1000", "fx_rate": None,
        "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z",
    })
    check(st in (400, 409), f"无可用汇率应拒单，实际 {st}")

    # 退款沿用原单锁定汇率：USD 110.00 全额退 → 结算币种 99.00
    c.post("/api/v1/orders/FX_1/complete", {
        "event_id": "EVT_FX_1C", "completed_at": "2026-01-05T12:00:00Z",
        "recorded_at": "2026-01-05T12:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/FX_1/refunds", {
        "event_id": "EVT_FX_1R", "refund_id": "FX_R1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "110.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "110.00",
        "fx_rate": None, "refunded_at": "2026-01-12T10:00:00Z",
        "recorded_at": "2026-01-12T10:00:01Z",
    })
    eq(st, 200, "跨境订单退款")
    totals = _order_net(c, "FX_1")
    for key, value in totals.items():
        eq(str(value), "0.00", f"跨境全额退款后 {key} 必须精确归零")


def scenario_withdrawals_and_reconciliation(c: Client):
    import threading

    store, rider, merchant, agent, _m2 = _r3_setup(c, "2")
    for i in range(3):
        _settle(c, f"WD_O{i}", store, rider, amount="1070.00")
    c.post("/api/v1/settlements/release", {
        "release_id": "REL_WD", "country": "DE", "release_until": "2026-01-20T00:00:00Z",
        "recorded_at": "2026-01-20T00:00:01Z",
    })
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    available = Decimal(bal["available_balance"])
    check(available > Decimal("100"), f"应有充足可用余额: {available}")

    # 同币种提现不扣点差
    st, wd = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_SAME", "entity_id": merchant, "amount": "50.00",
        "currency": "EUR", "requested_at": "2026-01-21T10:00:00Z",
        "recorded_at": "2026-01-21T10:00:02Z",
    })
    eq(st, 200, "同币种提现")
    eq(wd["payout_amount"], "50.00", "同币种不扣点差")
    eq(wd["status"], "PENDING", "受理后冻结")

    # 跨币种提现扣点差
    c.post("/api/v1/fx-rates/upsert", {
        "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
        "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, wd2 = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_USD", "entity_id": merchant, "amount": "20.00",
        "currency": "EUR", "payout_currency": "USD",
        "requested_at": "2026-01-21T10:00:00Z", "recorded_at": "2026-01-21T10:00:03Z",
    })
    eq(st, 200, "跨币种提现")
    eq(wd2["payout_amount"], "21.89", "20.00 * 1.0945 = 21.89")

    # 超可用余额 → 409
    st, _ = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_OVER", "entity_id": merchant, "amount": "999999.00",
        "currency": "EUR", "requested_at": "2026-01-21T10:00:00Z",
        "recorded_at": "2026-01-21T10:00:04Z",
    })
    eq(st, 409, "超可用余额应 409")

    # 高并发提现：可用余额绝不可被扣穿
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    available_before = Decimal(bal["available_balance"])
    results = []
    race_amount = Decimal("500.00")

    def fire(index: int):
        st, _ = c.post("/api/v1/withdrawals/request", {
            "withdrawal_id": f"WD_RACE_{index}", "entity_id": merchant,
            "amount": str(race_amount), "currency": "EUR",
            "requested_at": "2026-01-21T11:00:00Z", "recorded_at": "2026-01-21T11:00:01Z",
        })
        results.append(st)

    threads = [threading.Thread(target=fire, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    successes = sum(1 for s in results if s == 200)
    check(successes >= 1, "并发提现至少应成功一笔")
    check(successes * race_amount <= available_before,
          f"并发提现总额 {successes * race_amount} 不得超过可用余额 {available_before}")
    check(successes < 8, "超出可用余额的并发提现必须被拦截")
    st, bal = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    check(Decimal(bal["available_balance"]) >= Decimal("0"), "并发提现后可用余额不得为负")
    check(Decimal(bal["pending_withdrawal"]) > Decimal("0"), "提现本金应进冻结池")

    # 指定提现单号核销：paid + fee == payout 之和
    st, bs = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "B_MATCH", "atomic": True, "recorded_at": "2026-01-22T18:00:00Z",
        "statements": [{
            "bank_txn_id": "BT_MATCH", "entity_id": merchant, "currency": "EUR",
            "paid_amount": "49.00", "bank_fee": "1.00",
            "paid_at": "2026-01-22T17:00:00Z", "withdrawal_ids": ["WD_SAME"],
        }],
    })
    eq(bs["results"][0]["status"], "MATCHED", "指定单号应核销")
    st, snap = c.get("/api/v1/audit/snapshot", {"X-Actor-Id": "HQ"})
    wd_map = {w["withdrawal_id"]: w["status"] for w in snap["withdrawals"]}
    eq(wd_map["WD_SAME"], "RECONCILED", "核销后提现单结转")

    # 金额不等 → MISMATCH 且不动提现状态
    st, bs = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "B_MIS", "atomic": True, "recorded_at": "2026-01-22T19:00:00Z",
        "statements": [{
            "bank_txn_id": "BT_MIS", "entity_id": merchant, "currency": "EUR",
            "paid_amount": "10.00", "bank_fee": "0.00",
            "paid_at": "2026-01-22T18:00:00Z", "withdrawal_ids": ["WD_USD"],
        }],
    })
    eq(bs["results"][0]["status"], "MISMATCH", "金额不等应记 MISMATCH")

    # 未指定单号：自动凑单（先造一张 100.00 的待核销提现单）
    st, _ = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_AUTO", "entity_id": merchant, "amount": "100.00",
        "currency": "EUR", "requested_at": "2026-01-22T19:00:00Z",
        "recorded_at": "2026-01-22T19:00:01Z",
    })
    eq(st, 200, "凑单用提现单")
    st, bs = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "B_AUTO", "atomic": True, "recorded_at": "2026-01-22T20:00:00Z",
        "statements": [{
            "bank_txn_id": "BT_AUTO", "entity_id": merchant, "currency": "EUR",
            "paid_amount": "100.00", "bank_fee": "0.00",
            "paid_at": "2026-01-22T19:30:00Z", "withdrawal_ids": None,
        }],
    })
    eq(bs["results"][0]["status"], "MATCHED", "自动凑单应命中")
    eq(bs["results"][0]["matched_withdrawal_ids"], ["WD_AUTO"], "应精确命中 100.00 的提现单")

    # atomic 批次遇到非法明细 → 400 且整批回滚
    st, _ = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "B_BAD", "atomic": True, "recorded_at": "2026-01-22T21:00:00Z",
        "statements": [{
            "bank_txn_id": "BT_BAD", "entity_id": merchant, "currency": "EUR",
            "paid_amount": "-1.00", "bank_fee": "0.00",
            "paid_at": "2026-01-22T20:00:00Z", "withdrawal_ids": None,
        }],
    })
    eq(st, 400, "非法水单金额应 400")

    # 乱序补偿：水单先到、提现单后到
    st, bs = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "B_OOO", "atomic": True, "recorded_at": "2026-01-23T10:00:00Z",
        "statements": [{
            "bank_txn_id": "BT_OOO", "entity_id": agent, "currency": "EUR",
            "paid_amount": "9.00", "bank_fee": "1.00",
            "paid_at": "2026-01-23T09:00:00Z", "withdrawal_ids": ["WD_LATE"],
        }],
    })
    eq(bs["results"][0]["status"], "UNMATCHED", "提现单未到应暂存")
    st, _ = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_LATE", "entity_id": agent, "amount": "10.00",
        "currency": "EUR", "requested_at": "2026-01-23T11:00:00Z",
        "recorded_at": "2026-01-23T11:00:01Z",
    })
    eq(st, 200, "迟到提现单到达")
    st, snap = c.get("/api/v1/audit/snapshot", {"X-Actor-Id": "HQ"})
    stmt_map = {s["bank_txn_id"]: s["status"] for s in snap["bank_statements"]}
    eq(stmt_map["BT_OOO"], "MATCHED", "乱序水单应在提现单到达后自动配平")

    # 退汇冲正：本金退回 + 退汇费入总账
    st, ret = c.post("/api/v1/reconciliation/bank-return", {
        "return_id": "RET_1", "withdrawal_id": "WD_SAME", "return_fee": "2.00",
        "reason": "IBAN_CLOSED", "returned_at": "2026-01-25T10:00:00Z",
        "recorded_at": "2026-01-25T10:00:02Z",
    })
    eq(st, 200, "bank-return")
    eq(ret["status"], "RETURNED", "提现单置为退回")
    st, exp = c.get("/api/v1/orders/WD_O0/explain", {"X-Actor-Id": "HQ"})
    st, ledger_r = c.get(f"/api/v1/orgs/{merchant}/ledger", {"X-Actor-Id": merchant})
    fee_entries = [e for e in ledger_r["entries"] if e["entry_type"] == "BANK_RETURN_FEE"]
    eq(len(fee_entries), 1, "退汇费必须进总账")
    eq(fee_entries[0]["merchant_delta"], "-2.00", "主体记负")
    eq(fee_entries[0]["customer_cash_delta"], "-2.00", "外部资金流记负")


def scenario_period_close_and_routing(c: Client):
    store, rider, merchant, _ag, _m2 = _r3_setup(c, "3")
    _settle(c, "PC_1", store, rider, at="2026-01-05")
    st, r = c.post("/api/v1/periods/close", {
        "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
    })
    eq(st, 200, "periods/close")
    eq(r["closed"], True, "封账成功")
    check(r["entry_count"] >= 1, "应统计该期间分录数")
    st, r2 = c.post("/api/v1/periods/close", {
        "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
    })
    eq(r2["entry_count"], r["entry_count"], "重复关账幂等")

    st, status = c.get("/api/v1/periods/status?country=DE")
    eq(st, 200, "periods/status")
    periods = {p["period"]: p for p in status["periods"]}
    eq(periods["2026-01"]["closed"], True, "期间状态为已关账")

    # 已关账期间的新业务事件必须自动顺延到首个未关账期间
    st, _ = c.post("/api/v1/orders/PC_1/refunds", {
        "event_id": "EVT_PC_R", "refund_id": "PC_R1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "107.00",
        "refunded_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:01Z",
    })
    eq(st, 200, "跨期退款")
    st, exp = c.get("/api/v1/orders/PC_1/explain", {"X-Actor-Id": "HQ"})
    refund_entries = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"]
    eq(len(refund_entries), 1, "退款分录")
    eq(refund_entries[0]["period"], "2026-02", "已关账期间的事件必须顺延落账")


def scenario_store_transfer_modes(c: Client):
    # --- CLEAN_CUTOFF：老单责任继续归原商家 ---
    store, rider, merchant, agent, m2 = _r3_setup(c, "4")
    _settle(c, "TR_OLD", store, rider, at="2026-01-05")
    st, _ = c.post(f"/api/v1/stores/{store}/transfer", {
        "transfer_id": "TRF_CLEAN", "new_merchant_id": m2,
        "transfer_mode": "CLEAN_CUTOFF", "effective_from": "2026-02-01T00:00:00Z",
        "recorded_at": "2026-02-01T00:00:02Z",
    })
    eq(st, 200, "CLEAN_CUTOFF 过户")
    st, _ = c.post("/api/v1/orders/TR_OLD/refunds", {
        "event_id": "EVT_TR_R", "refund_id": "TR_R1", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "107.00",
        "refunded_at": "2026-02-10T10:00:00Z", "recorded_at": "2026-02-10T10:00:01Z",
    })
    eq(st, 200, "过户后老单退款")
    st, bal_old = c.get(f"/api/v1/accounts/{merchant}/balance?currency=EUR", {"X-Actor-Id": merchant})
    st, bal_new = c.get(f"/api/v1/accounts/{m2}/balance?currency=EUR", {"X-Actor-Id": m2})
    check(Decimal(bal_old["pending_balance"]) < Decimal("78.00"), "CLEAN_CUTOFF 老单退款应冲原商家")
    eq(bal_new["pending_balance"], "0.00", "CLEAN_CUTOFF 新商家不担老单责任")
    # 过户后的新单归新商家
    _settle(c, "TR_NEW", store, rider, at="2026-02-05")
    st, exp = c.get("/api/v1/orders/TR_NEW/explain", {"X-Actor-Id": "HQ"})
    eq(exp["attribution"]["merchant_id_at_occurrence"], m2, "过户后新单归新商家")
    eq(exp["attribution"]["current_merchant_id"], m2, "当前归属也是新商家")

    # --- ASSUME_LIABILITIES：在途款与后续责任改由新商家承接 ---
    store2, rider2, merchant2, agent2, m2b = _r3_setup(c, "5")
    _settle(c, "TA_OLD", store2, rider2, at="2026-01-05")
    st, bal = c.get(f"/api/v1/accounts/{merchant2}/balance?currency=EUR", {"X-Actor-Id": merchant2})
    eq(bal["pending_balance"], "78.00", "过户前在途款在原商家")
    st, _ = c.post(f"/api/v1/stores/{store2}/transfer", {
        "transfer_id": "TRF_ASSUME", "new_merchant_id": m2b,
        "transfer_mode": "ASSUME_LIABILITIES", "effective_from": "2026-02-01T00:00:00Z",
        "recorded_at": "2026-02-01T00:00:02Z",
    })
    eq(st, 200, "ASSUME_LIABILITIES 过户")
    st, bal_old = c.get(f"/api/v1/accounts/{merchant2}/balance?currency=EUR", {"X-Actor-Id": merchant2})
    st, bal_new = c.get(f"/api/v1/accounts/{m2b}/balance?currency=EUR", {"X-Actor-Id": m2b})
    eq(bal_old["pending_balance"], "0.00", "在途款应从原商家转出")
    eq(bal_new["pending_balance"], "78.00", "在途款应由新商家承接")
    st, _ = c.post("/api/v1/orders/TA_OLD/refunds", {
        "event_id": "EVT_TA_R", "refund_id": "TA_R1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "107.00",
        "refunded_at": "2026-02-10T10:00:00Z", "recorded_at": "2026-02-10T10:00:01Z",
    })
    eq(st, 200, "承债交割后老单退款")
    st, bal_new = c.get(f"/api/v1/accounts/{m2b}/balance?currency=EUR", {"X-Actor-Id": m2b})
    eq(bal_new["pending_balance"], "0.00", "承债交割后老单退款应冲新商家在途款")


def scenario_rebates_and_audit(c: Client):
    store, rider, merchant, _ag, _m2 = _r3_setup(c, "6")
    _settle(c, "RB_1", store, rider, amount="1070.00", at="2026-01-05")
    c.post("/api/v1/periods/close", {
        "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
    })
    st, r = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_R3", "country": "DE", "year": 2026,
        "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq(st, 200, "rebates/recalculate")
    check(r["resolved_period"] != "2026-01", "落账期间必须避开已关账期间")
    eq(r["resolved_period"], "2027-01", "应自动推导到最早可用未关账期间")
    adj = r["adjustments"][0]
    eq(adj["merchant_id"], merchant, "返点对象")
    # 全年有效净成交额 1000.00 ≥ 100.00 门槛 → 返点 2% = 20.00 由平台返还商家
    eq(adj["delta_platform_net"], "-20.00", "平台返还年度返点")
    eq(adj["delta_merchant_net"], "20.00", "商家收到年度返点")
    st, r2 = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_R3", "country": "DE", "year": 2026,
        "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq(r2["adjustments"], r["adjustments"], "同一 recalc_id 幂等")
    st, r3 = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_R3_AGAIN", "country": "DE", "year": 2026,
        "recalculated_at": "2027-01-06T00:00:00Z",
    })
    eq(r3["adjustments"], [], "规则未变时不得重复记账")

    # 审计快照：仅 HQ 可调
    st, _ = c.get("/api/v1/audit/snapshot", {"X-Actor-Id": merchant})
    eq(st, 403, "非 HQ 调审计快照应 403")
    st, snap = c.get("/api/v1/audit/snapshot", {"X-Actor-Id": "HQ"})
    eq(st, 200, "HQ 审计快照")
    for key in ("orders", "ledger_entries", "accounts", "campaigns", "closed_periods",
                "withdrawals", "bank_statements", "pending_out_of_order"):
        check(key in snap, f"快照应包含 {key}")
    check(any(e["country"] == "DE" for e in snap["ledger_entries"]), "分录应带国家")
    st, snap2 = c.get("/api/v1/audit/snapshot?as_of=2026-01-06T00:00:00Z", {"X-Actor-Id": "HQ"})
    eq(snap2["as_of"], "2026-01-06T00:00:00Z", "as_of 回溯")
    check(len(snap2["ledger_entries"]) < len(snap["ledger_entries"]), "as_of 应过滤掉之后记录的分录")


def scenario_online_migration_from_round2(c: Client):
    """第 3 轮代码挂载第 2 轮老库：V3 表与补列在线升级，老数据与新接口同时可用。"""
    import sqlite3
    import migrations as mig_module

    tmp = tempfile.mkdtemp(prefix="gs_mig2_")
    db_file = Path(tmp) / "round2.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
        for sql in mig_module._V1 + mig_module._V2:
            conn.execute(sql)
        conn.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_meta (key, value) VALUES ('schema_version', '2')")
        mig_module.ensure_columns(conn)
        for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"),
                                ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1")]:
            conn.execute(
                """INSERT INTO org_nodes (node_id, node_type, parent_id, country, effective_from,
                   recorded_at, metadata, change_id) VALUES (?, ?, ?, 'DE', ?, ?, '{}', ?)""",
                (nid, ntype, pid, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", f"C_{nid}"),
            )
        conn.execute(
            """INSERT INTO riders (rider_id, agent_id, country, tier, effective_from, recorded_at)
               VALUES ('R_1', 'AG_1', 'DE', 'STANDARD', ?, ?)""",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            """INSERT INTO rules (rule_id, country, settlement_currency, currency_decimals,
               effective_from, effective_to, published_at, tax_mode, default_tax_rate,
               category_tax_rates, settlement_delay_days, commission_tiers, annual_rebate_tiers,
               ext_config) VALUES ('RULE_DE_1','DE','EUR',2,?,NULL,?,'INCLUSIVE','0.19',
               '{"FOOD":"0.07"}',1,
               '[{"min_gmv":"0.00","max_gmv":null,"platform_rate":"0.18","agent_rate":"0.04"}]',
               '[]','{}')""",
            ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            """INSERT INTO orders (order_id, event_id, channel, country, store_id, rider_id,
               order_currency, settlement_currency, fx_rate, customer_paid, order_customer_paid,
               lines_json, coupons_json, delivery_json, tax_charged, ordered_at, recorded_at,
               status, rule_id, merchant_id, agent_id, rider_agent_id, goods_gross, goods_net,
               tax_amount, delivery_fee, tax_breakdown_json, splits_json, detail_json, period,
               occurred_at, settled_recorded_at, funds_stage, due_date)
               VALUES ('OLD2_1','EO_OLD2','APP','DE','S_1','R_1','EUR','EUR','1','107.00','107.00',
               '[{"line_id":"L1","sku":"B1","category":"FOOD","unit_price":"107.00","qty":1}]',
               '[]','{"customer_delivery_fee":"0.00","rider_base_fee":"0.00","distance_surcharge":"0.00",
                 "weather_surcharge":"0.00","night_surcharge":"0.00"}',
               NULL,'2026-01-05T10:00:00Z','2026-01-05T10:00:01Z','COMPLETED','RULE_DE_1',
               'M_1','AG_1','AG_1','107.00','100.00','7.00','0.00','{"FOOD":"7.00"}',
               '{"customer_paid":"107.00","merchant_net":"78.00","platform_net":"18.00",
                 "agent_net":"4.00","rider_net":"0.00","tax_amount":"7.00"}',
               '{}','2026-01','2026-01-05T10:30:00Z','2026-01-05T10:30:01Z','PENDING',
               '2026-01-06T10:30:00Z')"""
        )
        conn.execute(
            """INSERT INTO ledger_entries (entry_id, order_id, entry_type, period, currency,
               merchant_id, agent_id, rider_id, merchant_delta, platform_delta, agent_delta,
               rider_delta, tax_delta, customer_cash_delta, occurred_at, recorded_at, explanation)
               VALUES ('LE_0001','OLD2_1','SETTLEMENT','2026-01','EUR','M_1','AG_1','R_1',
               '78.00','18.00','4.00','0.00','7.00','107.00','2026-01-05T10:30:00Z',
               '2026-01-05T10:30:01Z','Order completion settlement')"""
        )
        for entity, amount in (("M_1", "78.00"), ("AG_1", "4.00")):
            conn.execute(
                """INSERT INTO accounts (entity_id, currency, pending_balance, updated_at)
                   VALUES (?, 'EUR', ?, '2026-01-05T10:30:01Z')""",
                (entity, amount),
            )
            conn.execute(
                """INSERT INTO pending_allocations (order_id, entity_id, currency, amount, released,
                   created_at) VALUES ('OLD2_1', ?, 'EUR', ?, 0, '2026-01-05T10:30:01Z')""",
                (entity, amount),
            )
        conn.commit()
    finally:
        conn.close()

    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db_file)],
        cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        old = Client(base)
        ready = False
        for _ in range(40):
            try:
                st, h = old.get("/health")
                if st == 200 and h.get("status") == "ok":
                    ready = True
                    break
            except Exception:
                time.sleep(0.15)
        check(ready, "R3 代码应能在 R2 老库上正常启动")

        st, exp = old.get("/api/v1/orders/OLD2_1/explain", {"X-Actor-Id": "HQ"})
        eq(st, 200, "R2 老订单 explain")
        eq(exp["net_splits"]["merchant_net"], "78.00", "老订单分账未被破坏")

        # 第 2 轮接口仍可用
        st, _ = old.post("/api/v1/orders/OLD2_1/refunds", {
            "event_id": "EVT_OLD2_R", "refund_id": "OLD2_R1", "reason": "ORDER_ABORTED",
            "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
            "refund_delivery_amount": "0.00", "total_refund_to_customer": "107.00",
            "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:01Z",
        })
        eq(st, 200, "老订单退款仍可用")

        # 第 3 轮新接口在老库上可用
        st, _ = old.post("/api/v1/fx-rates/upsert", {
            "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
            "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
        })
        eq(st, 200, "老库上新增汇率接口可用")
        st, _ = old.post("/api/v1/periods/close", {
            "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
        })
        eq(st, 200, "老库上关账接口可用")
        st, snap = old.get("/api/v1/audit/snapshot", {"X-Actor-Id": "HQ"})
        eq(st, 200, "老库上审计快照可用")
        check(any(e["entry_id"] == "LE_0001" for e in snap["ledger_entries"]), "老分录应仍在快照中")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except Exception:
            proc.kill()


SCENARIOS = [
    scenario_contract_examples,
    scenario_cancel_matrix,
    scenario_exclusive_and_jpy,
    scenario_out_of_order_and_idempotency,
    scenario_permissions,
    scenario_store_status_and_release,
    scenario_tier_switch,
    scenario_fault_rollback,
    scenario_invalid_amounts,
    scenario_release_count_and_tax_rounding,
    scenario_campaign_budget_and_coupons,
    scenario_coupon_tax_and_commission_base,
    scenario_contract_override_priority,
    scenario_refund_matrix,
    scenario_staged_refund_and_adjustment,
    scenario_dispute_vas_debt,
    scenario_bracket_clawback,
    scenario_reports,
    scenario_online_migration_from_round1,
    scenario_fx_and_cross_currency,
    scenario_withdrawals_and_reconciliation,
    scenario_period_close_and_routing,
    scenario_store_transfer_modes,
    scenario_rebates_and_audit,
    scenario_online_migration_from_round2,
]


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_selftest_") as tmp:
        db_file = Path(tmp) / "selftest.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
             "--port", str(port), "--db", str(db_file)],
            cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            client = Client(base)
            ready = False
            for _ in range(40):
                try:
                    st, h = client.get("/health")
                    if st == 200 and h.get("status") == "ok":
                        ready = True
                        break
                except Exception:
                    time.sleep(0.15)
            check(ready, "服务未能在预期时间内就绪")

            for scenario in SCENARIOS:
                try:
                    scenario(client)
                    print(f"[PASS] {scenario.__name__}")
                except Exception as exc:  # noqa: BLE001
                    FAILURES.append(f"{scenario.__name__}: {exc}")
                    print(f"[FAIL] {scenario.__name__}: {exc}")
                    traceback.print_exc()

            if FAILURES:
                print(f"\n自测失败 {len(FAILURES)} 项：")
                for item in FAILURES:
                    print(f"  - {item}")
                return 1
            print("\n[PASS] 第 1 轮自测全部通过")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
