#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手自测：覆盖官方冒烟脚本未触及的财务边界、乱序、幂等、回滚、并发与跨轮在线迁移。

运行：``python selftest.py``（自带临时库与随机端口，不污染沙盒数据库）。
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
R1_SNAPSHOT = HERE.parent / "snapshots" / "round1"
FAILURES: list[str] = []
CHECKS = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if not condition:
        FAILURES.append(f"{label} :: {detail}")
        print(f"  [FAIL] {label} :: {detail}")


def eq(actual, expected, label: str) -> None:
    check(actual == expected, label, f"actual={actual!r} expected={expected!r}")


def money(value: str) -> Decimal:
    return Decimal(value)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Client:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})

    def get(self, path: str, headers: dict | None = None) -> tuple[int, dict]:
        return self.call("GET", path, None, headers)

    def post(self, path: str, body: dict, headers: dict | None = None) -> tuple[int, dict]:
        return self.call("POST", path, body, headers)


def five_party_sum(splits: dict) -> Decimal:
    return sum(money(splits[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))


def start_server(app_dir: Path, db_file: Path) -> tuple[subprocess.Popen, Client]:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    proc = subprocess.Popen(
        [sys.executable, str(app_dir / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
        cwd=str(app_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    client = Client(base)
    for _ in range(60):
        try:
            st, _ = client.get("/health")
            if st == 200:
                return proc, client
        except Exception:
            time.sleep(0.15)
    proc.terminate()
    raise RuntimeError(f"服务未启动: {app_dir}")


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()


def setup_orgs(c: Client) -> None:
    for node_id, node_type, parent in (
        ("HQ", "HQ", None),
        ("AGENT_DE_01", "AGENT", "HQ"),
        ("MERCH_DE_01", "MERCHANT", "AGENT_DE_01"),
        ("STORE_DE_01", "STORE", "MERCH_DE_01"),
        ("STORE_DE_02", "STORE", "MERCH_DE_01"),
        ("AGENT_DE_02", "AGENT", "HQ"),
        ("MERCH_DE_02", "MERCHANT", "AGENT_DE_02"),
        ("STORE_DE_03", "STORE", "MERCH_DE_02"),
    ):
        st, _ = c.post("/api/v1/orgs/upsert", {
            "change_id": f"CHG_{node_id}", "node_id": node_id, "node_type": node_type,
            "parent_id": parent, "country": "DE",
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
        eq(st, 200, f"orgs/upsert {node_id}")


DE_RULE = {
    "rule_id": "RULE_DE_2026_V1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
    "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
    "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
    "settlement_delay_days": 3,
    "commission_tiers": [
        {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
        {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
    ],
    "annual_rebate_tiers": [{"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}],
    "ext_config": {},
}

JP_RULE = {
    "rule_id": "RULE_JP_2026_V1", "country": "JP", "settlement_currency": "JPY", "currency_decimals": 0,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
    "tax_mode": "EXCLUSIVE", "default_tax_rate": "0.10", "category_tax_rates": {"FOOD": "0.08"},
    "settlement_delay_days": 1,
    "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.20", "agent_rate": "0.05"}],
    "annual_rebate_tiers": [], "ext_config": {},
}


def order_payload(order_id: str, **overrides) -> dict:
    payload = {
        "event_id": f"EVT_{order_id}", "channel": "APP", "order_id": order_id, "country": "DE",
        "store_id": "STORE_DE_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [
            {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
            {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
            {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
        ],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
            "distance_surcharge": "1.00", "weather_surcharge": "0.00", "night_surcharge": "0.00",
        },
        "customer_paid": "125.90", "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }
    payload.update(overrides)
    return payload


def complete(c: Client, order_id: str, at: str = "2026-01-05T12:35:00Z", event_id: str | None = None):
    return c.post(f"/api/v1/orders/{order_id}/complete", {
        "event_id": event_id or f"EVT_CMP_{order_id}", "rider_id": "RIDER_DE_01",
        "completed_at": at, "recorded_at": at.replace("35:00", "35:02"),
    })


# ====================================================================== Round 1 语义
def test_contract_examples(c: Client) -> None:
    print("[1] 契约示例复现（多税率含税价 + 金牌骑手 + 平台补贴吸收）")
    st, _ = c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_DE_01", "agent_id": "AGENT_DE_01", "country": "DE", "tier": "GOLD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "riders/upsert")
    st, _ = c.post("/api/v1/rules/publish", DE_RULE)
    eq(st, 200, "rules/publish DE")

    st, resp = c.post("/api/v1/orders/create", order_payload("ORD_1001"))
    eq(st, 200, "create ORD_1001")
    st, resp = complete(c, "ORD_1001")
    eq(st, 200, "complete ORD_1001")
    eq(resp["splits"], {
        "customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66",
        "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90",
    }, "契约示例五方分账")
    check(five_party_sum(resp["splits"]) == money(resp["splits"]["customer_paid"]), "五方守恒 ORD_1001")

    st, exp = c.get("/api/v1/orders/ORD_1001/explain", {"X-Actor-Id": "HQ"})
    eq(exp["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"}, "税目拆分")
    eq(exp["attribution"]["merchant_id_at_occurrence"], "MERCH_DE_01", "归属商家")
    eq(exp["rule_id_used"], "RULE_DE_2026_V1", "命中规则")
    eq(exp["ledger_entries"][0]["entry_type"], "SETTLEMENT", "分录类型")
    eq(exp["ledger_entries"][0]["period"], "2026-01", "会计期间")

    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_1002"))
    st, resp = c.post("/api/v1/orders/ORD_1002/cancel", {
        "event_id": "EVT_CAN_1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z",
    })
    eq(resp["splits"], {
        "customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05",
        "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67",
    }, "契约示例取消分账")


def test_tax_modes_and_currency(c: Client) -> None:
    print("[2] 价外税 / 实收税额覆盖 / 0 位小数币种")
    st, _ = c.post("/api/v1/rules/publish", {
        "rule_id": "RULE_FR_2026_V1", "country": "FR", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE", "tax_rate": "0.20", "category_tax_rates": {"FOOD": "0.10"},
        "settlement_delay_days": 2,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
        "annual_rebate_tiers": [], "ext_config": {},
    })
    eq(st, 200, "rules/publish FR（tax_rate 简写）")
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_FR_STORE", "node_id": "STORE_FR_01", "node_type": "STORE", "parent_id": "MERCH_DE_01",
        "country": "FR", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_FR_1", "channel": "APP", "order_id": "ORD_FR_1", "country": "FR",
        "store_id": "STORE_FR_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [
            {"line_id": "L1", "sku": "A", "category": "FOOD", "unit_price": "100.00", "qty": 1},
            {"line_id": "L2", "sku": "B", "category": "OTHER", "unit_price": "50.00", "qty": 1},
        ],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "174.00", "fx_rate": None,
        "ordered_at": "2026-02-01T10:00:00Z", "recorded_at": "2026-02-01T10:00:01Z",
    })
    st, resp = c.post("/api/v1/orders/ORD_FR_1/complete", {
        "event_id": "EVT_FR_1_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-02-01T10:30:00Z", "recorded_at": "2026-02-01T10:30:01Z",
    })
    eq(resp["splits"]["tax_amount"], "20.00", "价外税逐行计税")
    eq(resp["splits"]["platform_net"], "14.60", "价外税平台抽成（净额150×10% 减金牌补贴0.40）")
    eq(resp["splits"]["merchant_net"], "132.00", "价外税商家净额")
    check(five_party_sum(resp["splits"]) == money("174.00"), "价外税五方守恒")

    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_FR_2", "channel": "APP", "order_id": "ORD_FR_2", "country": "FR",
        "store_id": "STORE_FR_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [
            {"line_id": "L1", "sku": "A", "category": "FOOD", "unit_price": "100.00", "qty": 1},
            {"line_id": "L2", "sku": "B", "category": "OTHER", "unit_price": "50.00", "qty": 1},
        ],
        "tax_charged": "18.00", "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "172.00", "fx_rate": None,
        "ordered_at": "2026-02-01T11:00:00Z", "recorded_at": "2026-02-01T11:00:01Z",
    })
    st, resp = c.post("/api/v1/orders/ORD_FR_2/complete", {
        "event_id": "EVT_FR_2_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-02-01T11:30:00Z", "recorded_at": "2026-02-01T11:30:01Z",
    })
    eq(resp["splits"]["tax_amount"], "18.00", "实收税额覆盖生效")
    check(five_party_sum(resp["splits"]) == money("172.00"), "实收税额覆盖后守恒")

    st, _ = c.post("/api/v1/rules/publish", JP_RULE)
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_JP_STORE", "node_id": "STORE_JP_01", "node_type": "STORE", "parent_id": "MERCH_DE_01",
        "country": "JP", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_JP_1", "channel": "APP", "order_id": "ORD_JP_1", "country": "JP",
        "store_id": "STORE_JP_01", "rider_id": "RIDER_DE_01", "order_currency": "JPY",
        "lines": [{"line_id": "L1", "sku": "RAMEN", "category": "FOOD", "unit_price": "1000", "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "300", "rider_base_fee": "300",
                             "distance_surcharge": "0", "weather_surcharge": "0", "night_surcharge": "0"},
        "customer_paid": "1380", "fx_rate": None,
        "ordered_at": "2026-02-02T10:00:00Z", "recorded_at": "2026-02-02T10:00:01Z",
    })
    st, resp = c.post("/api/v1/orders/ORD_JP_1/complete", {
        "event_id": "EVT_JP_1_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-02-02T10:30:00Z", "recorded_at": "2026-02-02T10:30:01Z",
    })
    eq(resp["splits"]["tax_amount"], "80", "JPY 税额（1000×8% 取整）")
    check(all("." not in v for v in resp["splits"].values()), "JPY 输出无小数点", str(resp["splits"]))
    check(five_party_sum(resp["splits"]) == money("1380"), "JPY 五方守恒")


def test_cancel_matrix(c: Client) -> None:
    print("[3] 分阶段取消责任矩阵（3 阶段 × 3 责任方）")
    expected = {
        ("BEFORE_ACCEPT", "CUSTOMER"): "ZERO", ("BEFORE_ACCEPT", "MERCHANT"): "ZERO",
        ("BEFORE_ACCEPT", "PLATFORM"): "ZERO", ("PREPARING", "PLATFORM"): "ZERO",
        ("RIDER_PICKED_UP", "PLATFORM"): "ZERO", ("PREPARING", "MERCHANT"): "ZERO",
        ("RIDER_PICKED_UP", "MERCHANT"): "RIDER_BASE", ("PREPARING", "CUSTOMER"): "KEEP30",
        ("RIDER_PICKED_UP", "CUSTOMER"): "KEEP50",
    }
    index = 0
    for (stage, fault), mode in expected.items():
        index += 1
        order_id = f"ORD_CAN_{index}"
        st, _ = c.post("/api/v1/orders/create", order_payload(order_id))
        eq(st, 200, f"create {order_id}")
        st, resp = c.post(f"/api/v1/orders/{order_id}/cancel", {
            "event_id": f"EVT_CAN_M_{index}", "stage": stage, "fault_party": fault,
            "cancelled_at": "2026-03-05T12:15:00Z", "recorded_at": "2026-03-05T12:15:02Z",
        })
        eq(st, 200, f"cancel {order_id} {stage}/{fault}")
        splits = resp["splits"]
        check(five_party_sum(splits) == money(splits["customer_paid"]), f"守恒 {stage}/{fault}", str(splits))
        if mode == "ZERO":
            check(all(money(v) == 0 for v in splits.values()), f"全额退款 {stage}/{fault}", str(splits))
        elif mode == "RIDER_BASE":
            eq(splits["rider_net"], "5.00", f"商家责任空跑费 {stage}/{fault}")
            eq(splits["merchant_net"], "-5.00", f"商家赔付记负 {stage}/{fault}")
        elif mode == "KEEP30":
            eq(splits["customer_paid"], "36.27", f"扣留30% {stage}/{fault}")
            eq(splits["rider_net"], "0.00", f"备餐中取消骑手不得 {stage}/{fault}")
        elif mode == "KEEP50":
            eq(splits["customer_paid"], "65.45", f"扣留50%+全额配送费 {stage}/{fault}")
            eq(splits["rider_net"], "6.50", f"骑手照拿全额配送收入 {stage}/{fault}")


def test_out_of_order_and_idempotency(c: Client) -> None:
    print("[4] 乱序暂存汇合 + 多渠道幂等")
    st, resp = c.post("/api/v1/orders/ORD_OO_1/complete", {
        "event_id": "EVT_OO_CMP", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-04-05T12:35:00Z", "recorded_at": "2026-04-05T12:35:02Z",
    })
    check(st in (200, 202), "乱序 complete 返回码", str(st))
    eq(resp.get("status"), "PENDING_CREATE", "乱序暂存状态")
    st, resp = c.post("/api/v1/orders/create", order_payload("ORD_OO_1", ordered_at="2026-04-05T12:00:00Z",
                                                             recorded_at="2026-04-05T12:00:02Z"))
    eq(st, 200, "乱序后 create")
    st, exp = c.get("/api/v1/orders/ORD_OO_1/explain")
    eq(exp["status"], "COMPLETED", "乱序汇合后已完单")

    st, resp = c.post("/api/v1/orders/ORD_OO_1/complete", {
        "event_id": "EVT_OO_CMP", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-04-05T12:35:00Z", "recorded_at": "2026-04-05T12:35:02Z",
    })
    eq(resp.get("duplicate"), True, "重复 complete 标记 duplicate")
    st, resp = c.post("/api/v1/orders/create", order_payload("ORD_OO_1"))
    eq(resp.get("duplicate"), True, "重复 create 标记")
    st, _ = c.post("/api/v1/orders/ORD_OO_1/cancel", {
        "event_id": "EVT_OO_CAN", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-04-05T12:40:00Z", "recorded_at": "2026-04-05T12:40:02Z",
    })
    eq(st, 409, "完单后取消返回 409")

    st, _ = c.post("/api/v1/orders/ORD_OO_2/cancel", {
        "event_id": "EVT_OO2_CAN", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-04-06T12:15:00Z", "recorded_at": "2026-04-06T12:15:02Z",
    })
    check(st in (200, 202), "乱序 cancel 返回码")
    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_OO_2", ordered_at="2026-04-06T12:00:00Z",
                                                          recorded_at="2026-04-06T12:00:02Z"))
    st, exp = c.get("/api/v1/orders/ORD_OO_2/explain")
    eq(exp["status"], "CANCELLED", "乱序取消汇合")
    st, resp = c.post("/api/v1/orders/ORD_OO_2/cancel", {
        "event_id": "EVT_OO2_CAN", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-04-06T12:15:00Z", "recorded_at": "2026-04-06T12:15:02Z",
    })
    eq(st, 200, "重复 cancel")
    st, exp = c.get("/api/v1/orders/ORD_OO_2/explain")
    eq(len(exp["ledger_entries"]), 1, "重复取消不产生第二笔分录")


def test_store_status(c: Client) -> None:
    print("[5] 门店营业状态与在途单")
    st, _ = c.post("/api/v1/stores/STORE_DE_01/status", {
        "event_id": "ST_PAUSE", "status": "PAUSED", "reason": "maintenance",
        "effective_from": "2026-05-01T00:00:00Z", "recorded_at": "2026-05-01T00:00:00Z",
    })
    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_PAUSED", ordered_at="2026-05-02T10:00:00Z",
                                                          recorded_at="2026-05-02T10:00:01Z"))
    eq(st, 409, "暂停门店拒单")
    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_INFLIGHT", ordered_at="2026-04-30T10:00:00Z",
                                                          recorded_at="2026-04-30T10:00:01Z"))
    eq(st, 200, "暂停前下单成功")
    st, _ = c.post("/api/v1/orders/ORD_INFLIGHT/complete", {
        "event_id": "EVT_INFLIGHT_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-05-02T11:00:00Z", "recorded_at": "2026-05-02T11:00:01Z",
    })
    eq(st, 200, "在途单仍可完单")
    st, _ = c.post("/api/v1/stores/STORE_DE_01/status", {
        "event_id": "ST_RESUME", "status": "ACTIVE", "reason": "reopen",
        "effective_from": "2026-05-03T00:00:00Z", "recorded_at": "2026-05-03T00:00:00Z",
    })
    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_RESUMED", ordered_at="2026-05-04T10:00:00Z",
                                                          recorded_at="2026-05-04T10:00:01Z"))
    eq(st, 200, "恢复后可接单")
    st, resp = c.post("/api/v1/stores/STORE_DE_01/status", {
        "event_id": "ST_RESUME", "status": "CLOSED", "reason": "dup",
        "effective_from": "2026-05-05T00:00:00Z", "recorded_at": "2026-05-05T00:00:00Z",
    })
    eq(resp["status"], "ACTIVE", "重复事件不覆盖状态")


def test_permissions(c: Client) -> None:
    print("[6] 信任域可见性")
    eq(c.get("/api/v1/orgs/MERCH_DE_01/tree", {"X-Actor-Id": "AGENT_DE_01"})[0], 200, "上级看下属")
    eq(c.get("/api/v1/orgs/AGENT_DE_01/tree", {"X-Actor-Id": "MERCH_DE_01"})[0], 403, "下级查上级被拦截")
    eq(c.get("/api/v1/orgs/MERCH_DE_02/tree", {"X-Actor-Id": "MERCH_DE_01"})[0], 403, "跨分支被拦截")
    eq(c.get("/api/v1/orgs/STORE_DE_02/tree", {"X-Actor-Id": "STORE_DE_01"})[0], 200, "同级互看")
    eq(c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "AGENT_DE_02"})[0], 403,
       "跨分支查账户被拦截")
    eq(c.get("/api/v1/accounts/RIDER_DE_01/balance?currency=EUR", {"X-Actor-Id": "AGENT_DE_01"})[0], 200,
       "代理看名下骑手账户")
    eq(c.get("/api/v1/accounts/RIDER_DE_01/balance?currency=EUR", {"X-Actor-Id": "AGENT_DE_02"})[0], 403,
       "他代理看骑手被拦截")
    eq(c.get("/api/v1/orgs/NO_SUCH_NODE/tree", {"X-Actor-Id": "HQ"})[0], 404, "未知组织返回 404")


def test_fault_injection(c: Client) -> None:
    print("[7] 中途故障注入与原子回滚")
    st, _ = c.post("/api/v1/orders/create", order_payload("ORD_FAULT_1", ordered_at="2026-06-01T10:00:00Z",
                                                          recorded_at="2026-06-01T10:00:01Z"))
    st, before = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    st, _ = c.post("/api/v1/orders/ORD_FAULT_1/complete", {
        "event_id": "EVT_FAULT_1", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-06-01T10:30:00Z", "recorded_at": "2026-06-01T10:30:01Z",
    }, {"X-Fault-After-Writes": "1"})
    eq(st, 500, "写计数故障注入返回 500")
    st, after = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    eq(after["pending_balance"], before["pending_balance"], "故障后余额无变化")
    st, exp = c.get("/api/v1/orders/ORD_FAULT_1/explain")
    eq(exp["status"], "CREATED", "故障后订单仍为 CREATED")
    eq(len(exp["ledger_entries"]), 0, "故障后无残留分录")

    for stage, event in (("FAIL_MID_SETTLEMENT", "EVT_FAULT_1B"), ("SOME_UNKNOWN_STAGE", "EVT_FAULT_1C")):
        st, _ = c.post("/api/v1/orders/ORD_FAULT_1/complete", {
            "event_id": event, "rider_id": "RIDER_DE_01",
            "completed_at": "2026-06-01T10:31:00Z", "recorded_at": "2026-06-01T10:31:01Z",
        }, {"X-Fault-Inject": stage})
        eq(st, 500, f"阶段故障注入 {stage} 返回 500")
        st, exp = c.get("/api/v1/orders/ORD_FAULT_1/explain")
        eq(exp["status"], "CREATED", f"{stage} 注入后订单仍为 CREATED")

    st, resp = c.post("/api/v1/orders/ORD_FAULT_1/complete", {
        "event_id": "EVT_FAULT_1D", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-06-01T10:33:00Z", "recorded_at": "2026-06-01T10:33:01Z",
    })
    eq(st, 200, "故障恢复后可正常结算")
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_FAULT", "country": "DE",
        "release_until": "2026-12-31T00:00:00Z", "recorded_at": "2026-12-31T00:00:01Z",
    }, {"X-Fault-Inject": "FAIL_MID_RELEASE"})
    eq(st, 500, "释放中途故障注入返回 500")
    st, exp = c.get("/api/v1/orders/ORD_FAULT_1/explain")
    eq(exp["funds_stage"], "PENDING", "释放故障后资金仍在担保池")


def test_release_and_as_of(c: Client) -> None:
    print("[8] T+N 担保释放、双时间线 as_of 与幂等释放")
    st, bal = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(bal["pending_balance"]) > 0, "释放前存在担保池余额", bal["pending_balance"])
    eq(bal["available_balance"], bal["settled_balance"], "可用余额不含担保池")

    st, rel = c.post("/api/v1/settlements/release", {
        "release_id": "REL_20260110", "country": "DE",
        "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:05Z",
    })
    eq(st, 200, "释放")
    check(rel["released_orders_count"] >= 1, "释放订单数", str(rel))
    st, rel2 = c.post("/api/v1/settlements/release", {
        "release_id": "REL_20260110", "country": "DE",
        "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:05Z",
    })
    eq(rel2["released_orders_count"], rel["released_orders_count"], "释放幂等")
    st, exp = c.get("/api/v1/orders/ORD_1001/explain")
    eq(exp["funds_stage"], "RELEASED", "释放后资金阶段")

    st, bal_past = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR&as_of=2026-01-06T00:00:00Z",
                         {"X-Actor-Id": "HQ"})
    check(money(bal_past["pending_balance"]) > 0, "as_of 过去时点仍在担保池", str(bal_past))
    st, exp_past = c.get("/api/v1/orders/ORD_1001/explain?as_of=2026-01-06T00:00:00Z")
    eq(exp_past["funds_stage"], "PENDING", "as_of 过去时点资金阶段")
    eq(c.get("/api/v1/orders/ORD_1001/explain?as_of=2026-01-01T00:00:00Z")[0], 404,
       "as_of 早于创建时点返回 404")


def test_progressive_tiers(c: Client) -> None:
    print("[9] 超额累进分段计费（跨越门槛当单分段）")
    base = {
        "channel": "APP", "country": "DE", "store_id": "STORE_DE_01", "rider_id": "RIDER_DE_01",
        "order_currency": "EUR", "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "fx_rate": None, "ordered_at": "2026-07-01T10:00:00Z", "recorded_at": "2026-07-01T10:00:01Z",
    }
    st, _ = c.post("/api/v1/orders/create", {
        **base, "event_id": "EVT_TIER_1", "order_id": "ORD_TIER_1",
        "lines": [{"line_id": "L1", "sku": "BULK", "category": "PACKAGING", "unit_price": "9000.00", "qty": 1}],
        "customer_paid": "9000.00",
    })
    st, resp = c.post("/api/v1/orders/ORD_TIER_1/complete", {
        "event_id": "EVT_TIER_1C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-07-01T11:00:00Z", "recorded_at": "2026-07-01T11:00:01Z",
    })
    eq(resp["splits"]["platform_net"], "1620.00", "首档 18%")
    eq(resp["splits"]["agent_net"], "360.00", "首档代理 4%")

    # 累计 9000 后再接 2000：前 1000 按一档、后 1000 按二档
    st, _ = c.post("/api/v1/orders/create", {
        **base, "event_id": "EVT_TIER_2", "order_id": "ORD_TIER_2",
        "lines": [{"line_id": "L1", "sku": "BULK", "category": "PACKAGING", "unit_price": "2000.00", "qty": 1}],
        "customer_paid": "2000.00",
    })
    st, resp = c.post("/api/v1/orders/ORD_TIER_2/complete", {
        "event_id": "EVT_TIER_2C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-07-01T12:00:00Z", "recorded_at": "2026-07-01T12:00:01Z",
    })
    eq(resp["splits"]["platform_net"], "320.00", "超额累进分段（180+140）")
    eq(resp["splits"]["agent_net"], "70.00", "超额累进代理分段（40+30）")


def test_gold_bonus_override(c: Client) -> None:
    print("[10] 金牌激励可通过 ext_config 覆盖")
    st, _ = c.post("/api/v1/rules/publish", {
        "rule_id": "RULE_SG_2026_V1", "country": "SG", "settlement_currency": "SGD", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.09", "category_tax_rates": {},
        "settlement_delay_days": 0,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.00"}],
        "annual_rebate_tiers": [], "ext_config": {"gold_rider_bonus_rate": "0.25"},
    })
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_SG_STORE", "node_id": "STORE_SG_01", "node_type": "STORE", "parent_id": "MERCH_DE_01",
        "country": "SG", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_SG_1", "channel": "APP", "order_id": "ORD_SG_1", "country": "SG",
        "store_id": "STORE_SG_01", "rider_id": "RIDER_DE_01", "order_currency": "SGD",
        "lines": [{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "100.00", "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "104.00", "fx_rate": None,
        "ordered_at": "2026-08-01T10:00:00Z", "recorded_at": "2026-08-01T10:00:01Z",
    })
    st, resp = c.post("/api/v1/orders/ORD_SG_1/complete", {
        "event_id": "EVT_SG_1C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-08-01T10:30:00Z", "recorded_at": "2026-08-01T10:30:01Z",
    })
    eq(resp["splits"]["rider_net"], "5.00", "金牌加成 25% 覆盖生效")


def test_validation(c: Client) -> None:
    print("[11] 非法入参")
    eq(c.post("/api/v1/orders/create", order_payload("ORD_BAD_1", customer_paid="-1.00"))[0], 400, "负金额 400")
    eq(c.post("/api/v1/orders/create", order_payload("ORD_BAD_2", lines=[
        {"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "10.00", "qty": 0}]))[0], 400, "数量为 0 返回 400")
    eq(c.post("/api/v1/orders/create", order_payload("ORD_BAD_3", lines=[
        {"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "abc", "qty": 1}]))[0], 400, "非法金额字符串 400")
    eq(c.post("/api/v1/orders/ORD_BAD_1/cancel", {
        "event_id": "EVT_BAD", "stage": "NOT_A_STAGE", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z",
    })[0], 400, "非法取消阶段 400")
    eq(c.get("/api/v1/rules/active?country=ZZ&at=2026-01-05T00:00:00Z")[0], 404, "无匹配规则 404")
    eq(c.post("/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_BAD", "country": "DE", "currency": "EUR", "budget_cap": "10.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.50",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })[0], 400, "活动三方比例之和不为 1 返回 400")


# ====================================================================== Round 2 语义
def test_campaigns_and_coupons(c: Client) -> None:
    print("[12] 联合营销预算池、券分摊与预算硬约束")
    st, _ = c.post("/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_DE_01", "country": "DE", "currency": "EUR", "budget_cap": "20.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "30.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "campaigns/upsert")
    st, _ = c.post("/api/v1/coupons/bind", {
        "coupon_id": "CPN_BIND_01", "campaign_id": "CAMP_DE_01", "discount_amount": "20.00",
        "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    eq(st, 200, "coupons/bind")

    # 券只在 FOOD 行分摊；商家自担 30% 冲减税基
    st, resp = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_1", coupons=[{"coupon_id": "CPN_BIND_01"}], customer_paid="105.90",
        ordered_at="2026-09-01T10:00:00Z", recorded_at="2026-09-01T10:00:01Z"))
    eq(st, 200, "带券下单")
    st, camp = c.get("/api/v1/campaigns/CAMP_DE_01")
    eq(camp["budget_used"], "14.00", "预算消耗=平台+代理补贴")
    eq(camp["budget_remaining"], "6.00", "预算剩余")
    eq(camp["orders_count"], 1, "活动订单数")

    st, resp = complete(c, "ORD_CPN_1", "2026-09-01T10:30:00Z")
    eq(st, 200, "带券完单")
    check(five_party_sum(resp["splits"]) == money(resp["splits"]["customer_paid"]), "带券五方守恒")
    # 商家自担 6.00 冲减 FOOD 行税基：107.00-6.00=101.00 -> FOOD 税 6.61；另有饮品税 1.90
    eq(resp["splits"]["tax_amount"], "8.51", "商家自担折扣降低税基")
    eq(resp["splits"]["platform_net"], "5.65", "平台佣金减平台补贴与配送差额")
    eq(resp["splits"]["agent_net"], "2.26", "代理佣金减代理补贴")

    # 同一券重复使用 -> 409
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_2", coupons=[{"coupon_id": "CPN_BIND_01"}], customer_paid="105.90",
        ordered_at="2026-09-01T11:00:00Z", recorded_at="2026-09-01T11:00:01Z"))
    eq(st, 409, "重复用券 409")

    # 预算不足 -> 409（剩余 6.00 < 本单补贴 14.00）
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_3", coupons=[{"coupon_id": None, "campaign_id": "CAMP_DE_01", "discount_amount": "20.00",
                               "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30"}],
        customer_paid="105.90", ordered_at="2026-09-01T12:00:00Z", recorded_at="2026-09-01T12:00:01Z"))
    eq(st, 409, "预算不足拒单 409")

    # 过期券 -> 409
    st, _ = c.post("/api/v1/coupons/bind", {
        "coupon_id": "CPN_EXPIRED", "campaign_id": "CAMP_DE_01", "discount_amount": "5.00",
        "user_id": "U2", "expires_at": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_4", coupons=[{"coupon_id": "CPN_EXPIRED"}], customer_paid="120.90",
        ordered_at="2026-09-01T13:00:00Z", recorded_at="2026-09-01T13:00:01Z"))
    eq(st, 409, "过期券 409")

    # 低于活动门槛 -> 409
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_5", coupons=[{"campaign_id": "CAMP_DE_01", "discount_amount": "1.00",
                               "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30"}],
        lines=[{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "10.00", "qty": 1}],
        delivery_pricing={"customer_delivery_fee": "0.00", "rider_base_fee": "0.00", "distance_surcharge": "0.00",
                          "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        customer_paid="9.00", ordered_at="2026-09-01T14:00:00Z", recorded_at="2026-09-01T14:00:01Z"))
    eq(st, 409, "低于活动门槛 409")

    # BEFORE_ACCEPT 全额无责取消：券退回可用 + 预算退还
    st, _ = c.post("/api/v1/coupons/bind", {
        "coupon_id": "CPN_RETURN", "campaign_id": "CAMP_DE_01", "discount_amount": "5.00",
        "user_id": "U3", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, before = c.get("/api/v1/campaigns/CAMP_DE_01")
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_6", coupons=[{"coupon_id": "CPN_RETURN"}], customer_paid="120.90",
        ordered_at="2026-09-02T10:00:00Z", recorded_at="2026-09-02T10:00:01Z"))
    eq(st, 200, "用券下单")
    st, mid = c.get("/api/v1/campaigns/CAMP_DE_01")
    eq(money(mid["budget_used"]) - money(before["budget_used"]), money("3.50"), "用券消耗预算")
    st, _ = c.post("/api/v1/orders/ORD_CPN_6/cancel", {
        "event_id": "EVT_CPN6_CAN", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-09-02T10:05:00Z", "recorded_at": "2026-09-02T10:05:01Z",
    })
    eq(st, 200, "无责取消")
    st, after = c.get("/api/v1/campaigns/CAMP_DE_01")
    eq(after["budget_used"], before["budget_used"], "无责取消退还活动预算")
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CPN_7", coupons=[{"coupon_id": "CPN_RETURN"}], customer_paid="120.90",
        ordered_at="2026-09-02T11:00:00Z", recorded_at="2026-09-02T11:00:01Z"))
    eq(st, 200, "取消后券恢复可用")


def test_contracts(c: Client) -> None:
    print("[13] 专属协议覆盖（门店 > 商家 > 国家规则）")
    st, _ = c.post("/api/v1/contracts/override", {
        "contract_id": "CTR_MERCH", "target_id": "MERCH_DE_01", "target_type": "MERCHANT",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
        "settlement_delay_days": 1,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "商家协议")
    st, _ = c.post("/api/v1/contracts/override", {
        "contract_id": "CTR_STORE", "target_id": "STORE_DE_02", "target_type": "STORE",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.05", "agent_rate": "0.01"}],
        "settlement_delay_days": 0,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "门店协议")

    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CTR_1", store_id="STORE_DE_01", ordered_at="2026-10-01T10:00:00Z",
        recorded_at="2026-10-01T10:00:01Z"))
    st, resp = complete(c, "ORD_CTR_1", "2026-10-01T10:30:00Z")
    eq(resp["splits"]["platform_net"], "9.70", "商家协议 10%（112×10% 减金牌配送差额 1.50）")
    st, exp = c.get("/api/v1/orders/ORD_CTR_1/explain")
    eq(exp["contract_id_used"], "CTR_MERCH", "命中商家协议")

    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_CTR_2", store_id="STORE_DE_02", ordered_at="2026-10-01T11:00:00Z",
        recorded_at="2026-10-01T11:00:01Z"))
    st, resp = complete(c, "ORD_CTR_2", "2026-10-01T11:30:00Z")
    eq(resp["splits"]["platform_net"], "4.10", "门店协议优先（112×5% 减配送差额 1.50）")
    st, exp = c.get("/api/v1/orders/ORD_CTR_2/explain")
    eq(exp["contract_id_used"], "CTR_STORE", "命中门店协议")


def test_refunds(c: Client) -> None:
    print("[14] 多次部分退款、责任归属与零尾差铁律")
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_REF_1", ordered_at="2026-11-01T10:00:00Z", recorded_at="2026-11-01T10:00:01Z"))
    st, resp = complete(c, "ORD_REF_1", "2026-11-01T10:30:00Z")
    eq(st, 200, "完单")

    # 商家餐损：骑手一分不扣
    st, resp = c.post("/api/v1/orders/ORD_REF_1/refunds", {
        "event_id": "EVT_REF_1A", "refund_id": "REF_1A", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "53.50",
        "refunded_at": "2026-11-02T10:00:00Z", "recorded_at": "2026-11-02T10:00:01Z",
    })
    eq(st, 200, "部分退款")
    st, exp = c.get("/api/v1/orders/ORD_REF_1/explain")
    eq(exp["net_splits"]["rider_net"], "6.50", "商家责任退款骑手不扣")
    check(sum(money(exp["net_splits"][k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
          == money(exp["net_splits"]["customer_paid"]), "退款后累计守恒", str(exp["net_splits"]))

    # 超退 -> 409
    st, _ = c.post("/api/v1/orders/ORD_REF_1/refunds", {
        "event_id": "EVT_REF_1B", "refund_id": "REF_1B", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "100.00"}],
        "total_refund_to_customer": "100.00",
        "refunded_at": "2026-11-02T11:00:00Z", "recorded_at": "2026-11-02T11:00:01Z",
    })
    eq(st, 409, "超退 409")

    # 重复退款幂等
    st, resp = c.post("/api/v1/orders/ORD_REF_1/refunds", {
        "event_id": "EVT_REF_1A", "refund_id": "REF_1A", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
        "total_refund_to_customer": "53.50",
        "refunded_at": "2026-11-02T10:00:00Z", "recorded_at": "2026-11-02T10:00:01Z",
    })
    eq(resp.get("duplicate"), True, "退款幂等")
    st, lst = c.get("/api/v1/orders/ORD_REF_1/refunds")
    eq(lst["refund_count"], 1, "退款条数")

    # 履约中止：累计退满 100% 五方精确归零
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_REF_2", ordered_at="2026-11-03T10:00:00Z", recorded_at="2026-11-03T10:00:01Z"))
    st, resp = complete(c, "ORD_REF_2", "2026-11-03T10:30:00Z")
    st, _ = c.post("/api/v1/orders/ORD_REF_2/refunds", {
        "event_id": "EVT_REF_2A", "refund_id": "REF_2A", "reason": "ORDER_ABORTED",
        "refund_items_amount": "40.00", "refund_delivery_amount": "0.00",
        "total_refund_to_customer": "40.00",
        "refunded_at": "2026-11-04T10:00:00Z", "recorded_at": "2026-11-04T10:00:01Z",
    })
    eq(st, 200, "第一次部分退款")
    st, _ = c.post("/api/v1/orders/ORD_REF_2/refunds", {
        "event_id": "EVT_REF_2B", "refund_id": "REF_2B", "reason": "ORDER_ABORTED",
        "refund_items_amount": "80.90", "refund_delivery_amount": "5.00",
        "total_refund_to_customer": "85.90",
        "refunded_at": "2026-11-04T11:00:00Z", "recorded_at": "2026-11-04T11:00:01Z",
    })
    eq(st, 200, "第二次退款至 100%")
    st, exp = c.get("/api/v1/orders/ORD_REF_2/explain")
    for key, value in exp["net_splits"].items():
        eq(value, "0.00", f"退满 100% 后 {key} 精确归零")
    eq(len(exp["ledger_entries"]), 3, "退款分录累计")

    # 平台关怀：平台全额承担，商家与骑手不变
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_REF_3", ordered_at="2026-11-05T10:00:00Z", recorded_at="2026-11-05T10:00:01Z"))
    st, base = complete(c, "ORD_REF_3", "2026-11-05T10:30:00Z")
    st, _ = c.post("/api/v1/orders/ORD_REF_3/refunds", {
        "event_id": "EVT_REF_3A", "refund_id": "REF_3A", "reason": "GOODWILL",
        "refund_items_amount": "10.00", "total_refund_to_customer": "10.00",
        "refunded_at": "2026-11-06T10:00:00Z", "recorded_at": "2026-11-06T10:00:01Z",
    })
    eq(st, 200, "关怀退款")
    st, exp = c.get("/api/v1/orders/ORD_REF_3/explain")
    eq(exp["net_splits"]["merchant_net"], base["splits"]["merchant_net"], "关怀退款商家不变")
    eq(exp["net_splits"]["rider_net"], base["splits"]["rider_net"], "关怀退款骑手不变")
    eq(exp["net_splits"]["tax_amount"], base["splits"]["tax_amount"], "关怀退款税额不变")
    eq(money(exp["net_splits"]["platform_net"]), money(base["splits"]["platform_net"]) - money("10.00"),
       "关怀退款平台承担")

    # 乱序退款：早于完单到达 -> 202 PENDING_ORDER，完单后自动回冲
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_REF_4", ordered_at="2026-11-07T10:00:00Z", recorded_at="2026-11-07T10:00:01Z"))
    st, resp = c.post("/api/v1/orders/ORD_REF_4/refunds", {
        "event_id": "EVT_REF_4A", "refund_id": "REF_4A", "reason": "MISSING_ITEM",
        "refund_items_amount": "20.00", "total_refund_to_customer": "20.00",
        "refunded_at": "2026-11-07T10:10:00Z", "recorded_at": "2026-11-07T10:10:01Z",
    })
    eq(st, 202, "乱序退款暂存 202")
    eq(resp["status"], "PENDING_ORDER", "乱序退款状态")
    st, _ = complete(c, "ORD_REF_4", "2026-11-07T10:30:00Z")
    eq(st, 200, "完单触发退款回冲")
    st, lst = c.get("/api/v1/orders/ORD_REF_4/refunds")
    eq(lst["refunds"][0]["status"], "APPLIED", "暂存退款已应用")
    st, exp = c.get("/api/v1/orders/ORD_REF_4/explain")
    eq(len(exp["ledger_entries"]), 2, "乱序退款落账")


def test_disputes_and_vas(c: Client) -> None:
    print("[15] 争议冻结/仲裁、增值扣费与穿仓欠款追偿")
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_DSP_1", ordered_at="2026-12-01T10:00:00Z", recorded_at="2026-12-01T10:00:01Z"))
    st, complete_resp = complete(c, "ORD_DSP_1", "2026-12-01T10:30:00Z")
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_DSP", "country": "DE",
        "release_until": "2026-12-31T00:00:00Z", "recorded_at": "2026-12-31T00:00:01Z",
    })
    st, before = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})

    st, resp = c.post("/api/v1/disputes/open", {
        "dispute_id": "DISP_01", "order_id": "ORD_DSP_1", "merchant_id": "MERCH_DE_01",
        "freeze_amount": "40.00", "currency": "EUR", "reason": "foreign object",
        "opened_at": "2027-01-01T09:00:00Z", "recorded_at": "2027-01-01T09:00:02Z",
    })
    eq(st, 200, "立案")
    eq(resp["frozen_amount"], "40.00", "冻结金额")
    st, frozen = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    eq(frozen["frozen_balance"], "40.00", "冻结池增加")
    eq(money(frozen["available_balance"]), money(before["available_balance"]) - money("40.00"),
       "可用余额相应减少")

    # 超额挂冻：允许，可用余额归零但不产生欠款
    st, _ = c.post("/api/v1/disputes/open", {
        "dispute_id": "DISP_OVER", "order_id": "ORD_DSP_1", "merchant_id": "MERCH_DE_01",
        "freeze_amount": "999999.00", "currency": "EUR", "reason": "risk control",
        "opened_at": "2027-01-01T09:30:00Z", "recorded_at": "2027-01-01T09:30:02Z",
    })
    st, over = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    eq(over["available_balance"], "0.00", "超额挂冻后可用为 0")
    eq(over["debt_balance"], "0.00", "超额挂冻不产生欠款")

    st, resp = c.post("/api/v1/disputes/DISP_OVER/resolve", {
        "event_id": "EVT_DRES_OVER", "verdict": "DISMISS", "penalty_total": "0.00",
        "merchant_penalty_ratio": "1.00", "occurred_at": "2027-01-02T10:00:00Z",
        "recorded_at": "2027-01-02T10:00:02Z",
    })
    eq(resp["status"], "RESOLVED", "超额冻结撤案")
    st, dsp = c.get("/api/v1/disputes/DISP_OVER")
    eq(dsp["frozen_amount"], "0.00", "撤案后解冻")

    # 商代共担罚没：五方和为 0
    st, _ = c.post("/api/v1/disputes/DISP_01/resolve", {
        "event_id": "EVT_DRES_01", "verdict": "SPLIT_LIABILITY", "penalty_total": "30.00",
        "merchant_penalty_ratio": "0.80", "occurred_at": "2027-01-03T10:00:00Z",
        "recorded_at": "2027-01-03T10:00:02Z",
    })
    eq(st, 200, "商代共担结案")
    st, exp = c.get("/api/v1/orders/ORD_DSP_1/explain")
    penalty = [e for e in exp["ledger_entries"] if e["entry_type"] == "DISPUTE_PENALTY"][0]
    eq(penalty["merchant_delta"], "-24.00", "商家承担 80%")
    eq(penalty["agent_delta"], "-6.00", "代理承担 20%")
    eq(penalty["platform_delta"], "30.00", "平台风控科目")
    check(sum(money(penalty[k]) for k in ("merchant_delta", "platform_delta", "agent_delta",
                                          "rider_delta", "tax_delta")) == money("0.00"),
          "罚没五方和为 0", str(penalty))

    # 增值服务费：商家 -(不含税+税)、平台 +不含税、税款 +税
    st, resp = c.post("/api/v1/value-added/charge", {
        "charge_id": "VAS_01", "merchant_id": "MERCH_DE_01", "country": "DE", "currency": "EUR",
        "service_type": "AD_BOOST", "amount_ex_tax": "100.00", "tax_rate": "0.19",
        "occurred_at": "2027-01-04T00:00:00Z", "recorded_at": "2027-01-04T00:00:02Z",
    })
    eq(st, 200, "增值扣费")
    eq(resp["total_charged"], "119.00", "含税总额")

    # 扣穿已释放净结余 -> 穿仓欠款
    st, _ = c.post("/api/v1/value-added/charge", {
        "charge_id": "VAS_BIG", "merchant_id": "MERCH_DE_01", "country": "DE", "currency": "EUR",
        "service_type": "SAAS", "amount_ex_tax": "100000.00", "tax_rate": "0.00",
        "occurred_at": "2027-01-05T00:00:00Z", "recorded_at": "2027-01-05T00:00:02Z",
    })
    eq(st, 200, "大额扣费")
    check(money(resp.get("debt_incurred", "0")) >= 0, "debt_incurred 非负")
    st, bal = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(bal["debt_balance"]) > 0, "扣穿后产生穿仓欠款", str(bal))
    eq(bal["available_balance"], "0.00", "欠款时可用为 0")

    # 欠款追偿：提前结转已满担保期的在途款冲抵
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_DEBT_1", ordered_at="2027-01-06T10:00:00Z", recorded_at="2027-01-06T10:00:01Z"))
    st, _ = complete(c, "ORD_DEBT_1", "2027-01-06T10:30:00Z")
    st, resp = c.post("/api/v1/debt/clawback", {
        "clawback_id": "CLAW_01", "merchant_id": "MERCH_DE_01", "currency": "EUR",
        "recorded_at": "2027-02-01T00:00:00Z",
    })
    eq(st, 200, "欠款追偿")
    check(money(resp["recovered_amount"]) > 0, "追回金额为正", str(resp))
    st, bal2 = c.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(bal2["debt_balance"]) < money(bal["debt_balance"]), "追偿后欠款下降",
          f"{bal['debt_balance']} -> {bal2['debt_balance']}")


def test_bracket_settlement(c: Client) -> None:
    print("[16] 月度超额累进阶梯清算回补（退单跌破门槛）")
    st, _ = c.post("/api/v1/rules/publish", {
        "rule_id": "RULE_NL_2026_V1", "country": "NL", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.00", "category_tax_rates": {},
        "settlement_delay_days": 0,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "1000.00", "platform_rate": "0.20", "agent_rate": "0.05"},
            {"min_gmv": "1000.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"},
        ],
        "annual_rebate_tiers": [], "ext_config": {},
    })
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_NL_AGENT", "node_id": "AGENT_NL_01", "node_type": "AGENT", "parent_id": "HQ",
        "country": "NL", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        "metadata": {},
    })
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_NL_MERCH", "node_id": "MERCH_NL_01", "node_type": "MERCHANT", "parent_id": "AGENT_NL_01",
        "country": "NL", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        "metadata": {},
    })
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_NL_STORE", "node_id": "STORE_NL_01", "node_type": "STORE", "parent_id": "MERCH_NL_01",
        "country": "NL", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        "metadata": {},
    })
    base = {
        "channel": "APP", "country": "NL", "store_id": "STORE_NL_01", "rider_id": "RIDER_DE_01",
        "order_currency": "EUR", "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "fx_rate": None, "ordered_at": "2026-03-01T10:00:00Z", "recorded_at": "2026-03-01T10:00:01Z",
    }
    st, _ = c.post("/api/v1/orders/create", {
        **base, "event_id": "EVT_NL_1", "order_id": "ORD_NL_1",
        "lines": [{"line_id": "L1", "sku": "BIG", "category": "FOOD", "unit_price": "1200.00", "qty": 1}],
        "customer_paid": "1200.00",
    })
    st, big = c.post("/api/v1/orders/ORD_NL_1/complete", {
        "event_id": "EVT_NL_1C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-03-01T11:00:00Z", "recorded_at": "2026-03-01T11:00:01Z",
    })
    eq(big["splits"]["platform_net"], "220.00", "大单跨门槛（200+20）")
    st, _ = c.post("/api/v1/orders/create", {
        **base, "event_id": "EVT_NL_2", "order_id": "ORD_NL_2",
        "lines": [{"line_id": "L1", "sku": "SMALL", "category": "FOOD", "unit_price": "100.00", "qty": 1}],
        "customer_paid": "100.00", "ordered_at": "2026-03-02T10:00:00Z", "recorded_at": "2026-03-02T10:00:01Z",
    })
    st, small = c.post("/api/v1/orders/ORD_NL_2/complete", {
        "event_id": "EVT_NL_2C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-03-02T11:00:00Z", "recorded_at": "2026-03-02T11:00:01Z",
    })
    eq(small["splits"]["platform_net"], "10.00", "小单享二档低费率")

    # 月底大单全额退款 -> 真实净成交额跌回门槛以下
    st, _ = c.post("/api/v1/orders/ORD_NL_1/refunds", {
        "event_id": "EVT_NL_REF", "refund_id": "REF_NL_1", "reason": "ORDER_ABORTED",
        "refund_items_amount": "1200.00", "total_refund_to_customer": "1200.00",
        "refunded_at": "2026-03-20T10:00:00Z", "recorded_at": "2026-03-20T10:00:01Z",
    })
    eq(st, 200, "大单全额退款")

    st, resp = c.post("/api/v1/periods/settle-brackets", {
        "settlement_id": "BRK_2026_03", "country": "NL", "period": "2026-03",
        "settled_at": "2026-03-31T23:59:00Z", "recorded_at": "2026-03-31T23:59:05Z",
    })
    eq(st, 200, "月度阶梯清算")
    check(resp["adjusted_merchants_count"] >= 1, "产生回补", str(resp))
    adj = resp["adjustments"][0]
    eq(adj["merchant_id"], "MERCH_NL_01", "回补商家")
    check(money(adj["delta_merchant_net"]) + money(adj["delta_platform_net"]) + money(adj["delta_agent_net"])
          == money("0.00"), "回补三方差额之和为 0", str(adj))
    # 全月真实有效净成交额 = 100.00，应缴平台佣金 20.00；已收 10.00 -> 需补 10.00
    eq(adj["delta_platform_net"], "10.00", "回补平台佣金差额")
    eq(adj["delta_agent_net"], "3.00", "回补代理佣金差额")
    eq(adj["delta_merchant_net"], "-13.00", "回补商家净额（平台10+代理3）")

    # 幂等：同一 settlement_id 重复调用不重复回补
    st, resp2 = c.post("/api/v1/periods/settle-brackets", {
        "settlement_id": "BRK_2026_03", "country": "NL", "period": "2026-03",
        "settled_at": "2026-03-31T23:59:00Z", "recorded_at": "2026-03-31T23:59:05Z",
    })
    eq(resp2["adjustments"], resp["adjustments"], "阶梯清算幂等")


def test_reports(c: Client) -> None:
    print("[17] 审计报表与越权隔离")
    st, ledger = c.get("/api/v1/orgs/MERCH_DE_01/ledger")
    eq(st, 200, "组织账本")
    check(ledger["entry_count"] > 0, "账本分录数", str(ledger["entry_count"]))
    totals = ledger["totals_by_currency"]["EUR"]
    check(money(totals["merchant_delta"]) + money(totals["platform_delta"]) + money(totals["agent_delta"])
          + money(totals["rider_delta"]) + money(totals["tax_delta"]) == money(totals["customer_cash_delta"]),
          "组织账本五方守恒", str(totals))
    eq(c.get("/api/v1/orgs/MERCH_DE_01/ledger", {"X-Actor-Id": "AGENT_DE_02"})[0], 403, "跨分支账本 403")
    eq(c.get("/api/v1/orgs/MERCH_DE_01/ledger?attribution_mode=CURRENT")[0], 200, "CURRENT 归属模式")
    eq(c.get("/api/v1/orgs/MERCH_DE_01/ledger?attribution_mode=BAD")[0], 400, "非法归属模式 400")

    st, stmt = c.get("/api/v1/riders/RIDER_DE_01/statement?currency=EUR")
    eq(st, 200, "骑手对账单")
    check(money(stmt["total_earned"]) == money(stmt["pending_balance"]) + money(stmt["settled_balance"]),
          "骑手总收入=担保+已入账", str(stmt))
    eq(c.get("/api/v1/riders/RIDER_DE_01/statement?currency=EUR", {"X-Actor-Id": "AGENT_DE_02"})[0], 403,
       "跨分支骑手对账单 403")

    st, inv = c.get("/api/v1/merchants/MERCH_DE_01/invoices/preview?period=2026-01&currency=EUR")
    eq(st, 200, "税票预览")
    check("total_tax" in inv and "net_merchant_revenue" in inv, "税票字段", str(inv))
    eq(c.get("/api/v1/merchants/MERCH_DE_01/invoices/preview?period=2026-01&currency=EUR",
             {"X-Actor-Id": "AGENT_DE_02"})[0], 403, "跨分支税票 403")


def test_concurrency(c: Client) -> None:
    print("[18] 并发创建+完单 + 并发抢券预算不超支")
    errors: list[str] = []
    results: list[dict] = []
    lock = threading.Lock()

    def worker(worker_id: int) -> None:
        for i in range(10):
            order_id = f"ORD_CONC_{worker_id}_{i}"
            st, _ = c.post("/api/v1/orders/create", order_payload(
                order_id, ordered_at="2027-03-01T10:00:00Z", recorded_at="2027-03-01T10:00:01Z"))
            if st != 200:
                with lock:
                    errors.append(f"create {order_id} -> {st}")
                continue
            st, resp = c.post(f"/api/v1/orders/{order_id}/complete", {
                "event_id": f"EVT_CONC_{worker_id}_{i}", "rider_id": "RIDER_DE_01",
                "completed_at": "2027-03-01T10:30:00Z", "recorded_at": "2027-03-01T10:30:01Z",
            })
            if st != 200:
                with lock:
                    errors.append(f"complete {order_id} -> {st}")
                continue
            with lock:
                results.append(resp["splits"])

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    eq(errors, [], "并发无错误")
    eq(len(results), 80, "并发完成 80 单")
    bad = [s for s in results if five_party_sum(s) != money(s["customer_paid"])]
    eq(bad, [], "并发下逐单守恒")

    # 并发抢券：预算 20.00，每单补贴 14.00，只应成功 1 单
    st, _ = c.post("/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_RACE", "country": "DE", "currency": "EUR", "budget_cap": "20.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "0.00", "allowed_categories": None,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z",
    })
    accepted: list[int] = []
    rejected: list[int] = []
    race_lock = threading.Lock()

    def race_worker(worker_id: int) -> None:
        st, _ = c.post("/api/v1/orders/create", order_payload(
            f"ORD_RACE_{worker_id}", coupons=[{"campaign_id": "CAMP_RACE", "discount_amount": "20.00",
                                               "platform_ratio": "0.60", "agent_ratio": "0.10",
                                               "merchant_ratio": "0.30"}],
            customer_paid="105.90", ordered_at="2027-04-01T10:00:00Z", recorded_at="2027-04-01T10:00:01Z"))
        with race_lock:
            (accepted if st == 200 else rejected).append(st)

    race_threads = [threading.Thread(target=race_worker, args=(w,)) for w in range(12)]
    for t in race_threads:
        t.start()
    for t in race_threads:
        t.join()
    eq(len(accepted), 1, "并发抢券仅 1 单成功（预算不超支）")
    check(all(code == 409 for code in rejected), "其余全部 409 拒单", str(rejected))
    st, camp = c.get("/api/v1/campaigns/CAMP_RACE")
    check(money(camp["budget_used"]) <= money("20.00"), "预算未扣穿", str(camp))


def test_online_migration() -> None:
    print("[19] 第 1 轮老库 → 第 2 轮代码在线平滑升级")
    if not (R1_SNAPSHOT / "app.py").exists():
        check(False, "R1 快照缺失", str(R1_SNAPSHOT))
        return
    with tempfile.TemporaryDirectory(prefix="gs_migrate_") as tmp:
        db_file = Path(tmp) / "legacy.db"
        proc, client = start_server(R1_SNAPSHOT, db_file)
        try:
            setup_orgs(client)
            st, _ = client.post("/api/v1/riders/upsert", {
                "rider_id": "RIDER_DE_01", "agent_id": "AGENT_DE_01", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
            })
            st, _ = client.post("/api/v1/rules/publish", DE_RULE)
            st, _ = client.post("/api/v1/orders/create", order_payload("ORD_LEGACY_1"))
            st, _ = client.post("/api/v1/orders/ORD_LEGACY_1/complete", {
                "event_id": "EVT_LEGACY_C", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
            })
            st, _ = client.post("/api/v1/orders/create", order_payload("ORD_LEGACY_2"))
            st, legacy_bal = client.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
            st, legacy_exp = client.get("/api/v1/orders/ORD_LEGACY_1/explain")
        finally:
            stop_server(proc)

        # 用第 2 轮代码直接挂载同一个库
        proc2, client2 = start_server(HERE, db_file)
        try:
            st, bal = client2.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
            eq(st, 200, "老库余额可查")
            eq(bal["pending_balance"], legacy_bal["pending_balance"], "老库担保池余额无损")
            st, exp = client2.get("/api/v1/orders/ORD_LEGACY_1/explain")
            eq(st, 200, "老订单可解释")
            eq(exp["net_splits"], legacy_exp["net_splits"], "老订单分账未被改写")
            eq(exp["status"], "COMPLETED", "老订单状态保持")

            # 老订单可用第 2 轮新接口退款
            st, resp = client2.post("/api/v1/orders/ORD_LEGACY_1/refunds", {
                "event_id": "EVT_LEGACY_REF", "refund_id": "REF_LEGACY_1", "reason": "ORDER_ABORTED",
                "refund_items_amount": "120.90", "refund_delivery_amount": "5.00",
                "total_refund_to_customer": "125.90",
                "refunded_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:01Z",
            })
            eq(st, 200, "老订单支持退款")
            st, exp = client2.get("/api/v1/orders/ORD_LEGACY_1/explain")
            for key, value in exp["net_splits"].items():
                eq(value, "0.00", f"老订单退满 100% 后 {key} 归零")

            # 老订单未完单仍可正常完单
            st, resp = client2.post("/api/v1/orders/ORD_LEGACY_2/complete", {
                "event_id": "EVT_LEGACY2_C", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-21T12:35:00Z", "recorded_at": "2026-01-21T12:35:02Z",
            })
            eq(st, 200, "老订单可继续完单")
            check(five_party_sum(resp["splits"]) == money(resp["splits"]["customer_paid"]), "老订单完单守恒")
            st, _ = client2.post("/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_LEGACY", "country": "DE", "period": "2026-01",
                "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z",
            })
            eq(st, 200, "老库可跑月度阶梯清算")
        finally:
            stop_server(proc2)


# ====================================================================== Round 3 语义
AT_RULE = {
    "rule_id": "RULE_AT_2026_V1", "country": "AT", "settlement_currency": "EUR", "currency_decimals": 2,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
    "tax_mode": "INCLUSIVE", "default_tax_rate": "0.00", "category_tax_rates": {},
    "settlement_delay_days": 1,
    "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
    "annual_rebate_tiers": [{"min_annual_gmv": "100.00", "rebate_rate": "0.05"}],
    "ext_config": {},
}


def setup_at(c: Client) -> None:
    for node_id, node_type, parent in (
        ("AGENT_AT_01", "AGENT", "HQ"),
        ("MERCH_AT_01", "MERCHANT", "AGENT_AT_01"),
        ("STORE_AT_01", "STORE", "MERCH_AT_01"),
        ("MERCH_AT_02", "MERCHANT", "AGENT_AT_01"),
    ):
        st, _ = c.post("/api/v1/orgs/upsert", {
            "change_id": f"CHG_{node_id}", "node_id": node_id, "node_type": node_type, "parent_id": parent,
            "country": "AT", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
            "metadata": {},
        })
        eq(st, 200, f"orgs/upsert {node_id}")
    st, _ = c.post("/api/v1/rules/publish", AT_RULE)
    eq(st, 200, "rules/publish AT")


def at_order(c: Client, order_id: str, amount: str = "200.00", store_id: str = "STORE_AT_01",
             ordered_at: str = "2026-01-05T10:00:00Z", recorded_at: str = "2026-01-05T10:00:01Z"):
    return c.post("/api/v1/orders/create", {
        "event_id": f"EVT_{order_id}", "channel": "APP", "order_id": order_id, "country": "AT",
        "store_id": store_id, "rider_id": "RIDER_AT_01", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": amount, "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": amount, "fx_rate": None,
        "ordered_at": ordered_at, "recorded_at": recorded_at,
    })


def test_fx_rates(c: Client) -> None:
    print("[20] 汇率牌价、折后提现牌价与跨境订单自动锁汇")
    st, _ = c.post("/api/v1/fx-rates/upsert", {
        "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
        "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq(st, 200, "fx-rates/upsert")
    st, qt = c.get("/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")
    eq(st, 200, "fx-rates/quote")
    eq(qt["rate"], "1.1000", "中间牌价")
    eq(qt["spread_bps"], 50, "点差")
    eq(qt["effective_rate_after_spread"], "1.0945", "折后牌价")
    st, same = c.get("/api/v1/fx-rates/quote?base=EUR&quote=EUR&date=2026-01-15")
    eq(same["rate"], "1.0000", "同币种牌价为 1")
    eq(c.get("/api/v1/fx-rates/quote?base=EUR&quote=JPY&date=2026-01-15")[0], 404, "未配置牌价 404")

    # 跨境订单未传 fx_rate：自动锁定 USD->EUR（取倒数 1/1.1000）
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_STORE_USD", "node_id": "STORE_DE_01", "node_type": "STORE", "parent_id": "MERCH_DE_01",
        "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        "metadata": {},
    })
    st, resp = c.post("/api/v1/orders/create", order_payload(
        "ORD_FX_1", order_currency="USD", fx_rate=None,
        lines=[{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "110.00", "qty": 1}],
        delivery_pricing={"customer_delivery_fee": "0.00", "rider_base_fee": "0.00", "distance_surcharge": "0.00",
                          "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        customer_paid="110.00", ordered_at="2026-10-05T10:00:00Z", recorded_at="2026-10-05T10:00:01Z"))
    eq(st, 200, "跨境订单自动锁汇下单")
    st, resp = complete(c, "ORD_FX_1", "2026-10-05T10:30:00Z")
    eq(st, 200, "跨境订单完单")
    check(five_party_sum(resp["splits"]) == money(resp["splits"]["customer_paid"]), "跨境订单守恒")
    st, exp = c.get("/api/v1/orders/ORD_FX_1/explain")
    eq(exp["settlement_currency"], "EUR", "结算币种")
    check(money(exp["fx_rate_used"]) > money("0.90") and money(exp["fx_rate_used"]) < money("0.92"),
          "锁定汇率约为 1/1.1", exp["fx_rate_used"])
    eq(exp["net_splits"]["customer_paid"], "100.00", "110 USD 按锁定汇率折算为 100 EUR")

    # 无可用牌价 -> 拒绝建单
    st, _ = c.post("/api/v1/orders/create", order_payload(
        "ORD_FX_2", order_currency="JPY", fx_rate=None,
        lines=[{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "1000", "qty": 1}],
        delivery_pricing={"customer_delivery_fee": "0.00", "rider_base_fee": "0.00", "distance_surcharge": "0.00",
                          "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        customer_paid="1000", ordered_at="2026-10-06T10:00:00Z", recorded_at="2026-10-06T10:00:01Z"))
    eq(st, 409, "缺少牌价拒绝建单")


def test_withdrawals(c: Client) -> None:
    print("[21] 提现风控拦截、跨币种点差打款与并发防超扣")
    for node_id, node_type, parent in (
        ("AGENT_WD_01", "AGENT", "HQ"),
        ("MERCH_WD_01", "MERCHANT", "AGENT_WD_01"),
        ("STORE_WD_01", "STORE", "MERCH_WD_01"),
    ):
        st, _ = c.post("/api/v1/orgs/upsert", {
            "change_id": f"CHG_{node_id}", "node_id": node_id, "node_type": node_type, "parent_id": parent,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
            "metadata": {},
        })
        eq(st, 200, f"orgs/upsert {node_id}")
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_WD_SEED", "channel": "APP", "order_id": "ORD_WD_SEED", "country": "DE",
        "store_id": "STORE_WD_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "sku": "X", "category": "PACKAGING", "unit_price": "1000.00", "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "1000.00", "fx_rate": None,
        "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/ORD_WD_SEED/complete", {
        "event_id": "EVT_WD_SEED_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z",
    })
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_WD_SEED", "country": "DE",
        "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z",
    })
    st, bal = c.get("/api/v1/accounts/MERCH_WD_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    available = money(bal["available_balance"])
    check(available > money("30.00"), "提现前可用余额充足", bal["available_balance"])

    st, resp = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_FX_1", "entity_id": "MERCH_WD_01", "amount": "50.00",
        "currency": "EUR", "payout_currency": "USD",
        "requested_at": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z",
    })
    eq(st, 200, "跨币种提现")
    eq(resp["payout_amount"], "54.73", "扣点差后打款金额")
    eq(resp["status"], "PENDING", "提现状态")
    st, bal2 = c.get("/api/v1/accounts/MERCH_WD_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    eq(bal2["pending_withdrawal"], "50.00", "提现中本金冻结")
    check(money(bal2["available_balance"]) == available - money("50.00"), "可用余额扣减提现中本金",
          f"{bal['available_balance']} -> {bal2['available_balance']}")

    # 幂等
    st, resp = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_FX_1", "entity_id": "MERCH_WD_01", "amount": "50.00",
        "currency": "EUR", "payout_currency": "USD",
        "requested_at": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z",
    })
    eq(resp.get("duplicate"), True, "提现幂等")

    # 金额非法 / 超出可用 / 存在欠款
    eq(c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_BAD", "entity_id": "MERCH_WD_01", "amount": "0.00", "currency": "EUR",
        "requested_at": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z",
    })[0], 400, "非正金额 400")
    eq(c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_OVER", "entity_id": "MERCH_WD_01", "amount": "9999999.00", "currency": "EUR",
        "requested_at": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z",
    })[0], 409, "超出可用余额 409")
    st, _ = c.post("/api/v1/value-added/charge", {
        "charge_id": "VAS_WD_DEBT", "merchant_id": "MERCH_WD_01", "country": "DE", "currency": "EUR",
        "service_type": "SAAS", "amount_ex_tax": "999999.00", "tax_rate": "0.00",
        "occurred_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:01Z",
    })
    eq(c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_DEBT", "entity_id": "MERCH_WD_01", "amount": "1.00", "currency": "EUR",
        "requested_at": "2026-02-03T00:00:00Z", "recorded_at": "2026-02-03T00:00:01Z",
    })[0], 409, "存在穿仓欠款时拦截提现 409")

    # 并发提现防超扣（换用干净的 AT 商家）
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_MERCH_RACE", "node_id": "MERCH_RACE_01", "node_type": "MERCHANT",
        "parent_id": "AGENT_DE_01", "country": "DE",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_STORE_RACE", "node_id": "STORE_RACE_01", "node_type": "STORE",
        "parent_id": "MERCH_RACE_01", "country": "DE",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_RACE_SEED", "channel": "APP", "order_id": "ORD_RACE_SEED", "country": "DE",
        "store_id": "STORE_RACE_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "sku": "X", "category": "PACKAGING", "unit_price": "500.00", "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "500.00", "fx_rate": None,
        "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/ORD_RACE_SEED/complete", {
        "event_id": "EVT_RACE_SEED_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z",
    })
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_RACE_SEED", "country": "DE",
        "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z",
    })
    st, bal3 = c.get("/api/v1/accounts/MERCH_RACE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    avail = money(bal3["available_balance"])
    each = money("10.00")
    expected_ok = int(avail // each)
    accepted: list[int] = []
    rejected: list[int] = []
    lock = threading.Lock()

    def wd_worker(idx: int) -> None:
        st, _ = c.post("/api/v1/withdrawals/request", {
            "withdrawal_id": f"WD_RACE_{idx}", "entity_id": "MERCH_RACE_01", "amount": "10.00",
            "currency": "EUR", "requested_at": "2027-05-01T10:00:00Z", "recorded_at": "2027-05-01T10:00:01Z",
        })
        with lock:
            (accepted if st == 200 else rejected).append(st)

    threads = [threading.Thread(target=wd_worker, args=(i,)) for i in range(expected_ok + 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    eq(len(accepted), expected_ok, "并发提现不超扣")
    check(all(code == 409 for code in rejected), "超扣全部 409", str(rejected))


def test_bank_reconciliation(c: Client) -> None:
    print("[22] 银行回单对账：指定核销、自动凑单、乱序补偿与原子回滚")
    for node_id, node_type, parent in (
        ("AGENT_BR_01", "AGENT", "HQ"),
        ("MERCH_BR_01", "MERCHANT", "AGENT_BR_01"),
        ("STORE_BR_01", "STORE", "MERCH_BR_01"),
    ):
        st, _ = c.post("/api/v1/orgs/upsert", {
            "change_id": f"CHG_{node_id}", "node_id": node_id, "node_type": node_type, "parent_id": parent,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
            "metadata": {},
        })
    st, _ = c.post("/api/v1/orders/create", {
        "event_id": "EVT_BR_SEED", "channel": "APP", "order_id": "ORD_BR_SEED", "country": "DE",
        "store_id": "STORE_BR_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "sku": "X", "category": "PACKAGING", "unit_price": "1000.00", "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "1000.00", "fx_rate": None,
        "ordered_at": "2026-01-05T10:00:00Z", "recorded_at": "2026-01-05T10:00:01Z",
    })
    st, _ = c.post("/api/v1/orders/ORD_BR_SEED/complete", {
        "event_id": "EVT_BR_SEED_C", "rider_id": "RIDER_DE_01",
        "completed_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z",
    })
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_BR_SEED", "country": "DE",
        "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z",
    })
    for wid, amount in (("WD_S1", "10.00"), ("WD_S2", "20.00"), ("WD_S3", "30.00")):
        st, _ = c.post("/api/v1/withdrawals/request", {
            "withdrawal_id": wid, "entity_id": "MERCH_BR_01", "amount": amount, "currency": "EUR",
            "requested_at": "2027-06-01T10:00:00Z", "recorded_at": "2027-06-01T10:00:01Z",
        })
        eq(st, 200, f"提现 {wid}")

    # 自动凑单：49.00 + 1.00 = 50.00 = WD_S2 + WD_S3
    st, resp = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_AUTO", "atomic": True, "recorded_at": "2027-06-02T10:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_AUTO", "entity_id": "MERCH_BR_01", "currency": "EUR",
            "paid_amount": "49.00", "bank_fee": "1.00", "paid_at": "2027-06-02T09:00:00Z",
            "withdrawal_ids": [],
        }],
    })
    eq(st, 200, "自动凑单对账")
    eq(resp["results"][0]["status"], "MATCHED", "凑单命中")
    eq(sorted(resp["results"][0]["matched_withdrawal_ids"]), ["WD_S2", "WD_S3"], "凑单命中单号")

    # 指定单号但金额不等 -> MISMATCH
    st, resp = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_MISMATCH", "atomic": True, "recorded_at": "2027-06-02T11:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_MISMATCH", "entity_id": "MERCH_BR_01", "currency": "EUR",
            "paid_amount": "9.00", "bank_fee": "0.00", "paid_at": "2027-06-02T10:30:00Z",
            "withdrawal_ids": ["WD_S1"],
        }],
    })
    eq(resp["results"][0]["status"], "MISMATCH", "金额不等记 MISMATCH")
    st, wd = c.get("/api/v1/audit/snapshot")
    still_pending = [w for w in wd["withdrawals"] if w["withdrawal_id"] == "WD_S1"]
    eq(still_pending[0]["status"], "PENDING", "MISMATCH 不动提现状态")

    # 乱序：水单先到，提现单后到 -> 先 UNMATCHED，到达后自动核销
    st, resp = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_OO", "atomic": True, "recorded_at": "2027-06-03T10:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_OO", "entity_id": "MERCH_BR_01", "currency": "EUR",
            "paid_amount": "15.00", "bank_fee": "0.00", "paid_at": "2027-06-03T09:00:00Z",
            "withdrawal_ids": ["WD_LATE"],
        }],
    })
    eq(resp["results"][0]["status"], "UNMATCHED", "提现单未到暂存 UNMATCHED")
    st, _ = c.post("/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_LATE", "entity_id": "MERCH_BR_01", "amount": "15.00", "currency": "EUR",
        "requested_at": "2027-06-03T10:30:00Z", "recorded_at": "2027-06-03T10:30:01Z",
    })
    eq(st, 200, "迟到提现单到达")
    st, snap = c.get("/api/v1/audit/snapshot")
    stmt = [x for x in snap["bank_statements"] if x["bank_txn_id"] == "BTX_OO"][0]
    eq(stmt["status"], "MATCHED", "乱序补偿后自动核销")
    wd = [w for w in snap["withdrawals"] if w["withdrawal_id"] == "WD_LATE"][0]
    eq(wd["status"], "RECONCILED", "迟到提现单已核销")

    # atomic 批次遇到非法明细 -> 400 且整批回滚
    st, _ = c.post("/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_ATOMIC", "atomic": True, "recorded_at": "2027-06-04T10:00:00Z",
        "statements": [
            {"bank_txn_id": "BTX_OK", "entity_id": "MERCH_BR_01", "currency": "EUR",
             "paid_amount": "10.00", "bank_fee": "0.00", "paid_at": "2027-06-04T09:00:00Z",
             "withdrawal_ids": ["WD_S1"]},
            {"bank_txn_id": "BTX_BAD", "entity_id": "MERCH_BR_01", "currency": "EUR",
             "paid_amount": "-5.00", "bank_fee": "0.00", "paid_at": "2027-06-04T09:00:00Z"},
        ],
    })
    eq(st, 400, "非法明细整批 400")
    st, snap = c.get("/api/v1/audit/snapshot")
    check(not any(x["bank_txn_id"] == "BTX_OK" for x in snap["bank_statements"]),
          "原子批次整批回滚（合法明细也不落库）")
    wd = [w for w in snap["withdrawals"] if w["withdrawal_id"] == "WD_S1"][0]
    eq(wd["status"], "PENDING", "原子回滚后提现状态不变")

    # 退汇冲正
    st, bal_before = c.get("/api/v1/accounts/MERCH_BR_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    st, resp = c.post("/api/v1/reconciliation/bank-return", {
        "return_id": "RET_1", "withdrawal_id": "WD_S1", "return_fee": "2.00", "reason": "IBAN_CLOSED",
        "returned_at": "2027-06-05T10:00:00Z", "recorded_at": "2027-06-05T10:00:02Z",
    })
    eq(st, 200, "银行退汇")
    eq(resp["status"], "RETURNED", "退汇状态")
    st, bal_after = c.get("/api/v1/accounts/MERCH_BR_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(bal_after["available_balance"]) > money(bal_before["available_balance"]),
          "本金退回已结算池", f"{bal_before['available_balance']} -> {bal_after['available_balance']}")
    st, snap = c.get("/api/v1/audit/snapshot")
    fee_entry = [e for e in snap["ledger_entries"] if e["entry_type"] == "BANK_RETURN_FEE"]
    check(len(fee_entry) == 1, "退汇费写入总账")
    eq(fee_entry[0]["customer_cash_delta"], "-2.00", "退汇费外部资金流")
    eq(fee_entry[0]["merchant_delta"], "-2.00", "退汇费由主体承担")
    eq(c.post("/api/v1/reconciliation/bank-return", {
        "return_id": "RET_UNKNOWN", "withdrawal_id": "WD_NOT_EXIST", "return_fee": "1.00",
        "returned_at": "2027-06-05T10:00:00Z", "recorded_at": "2027-06-05T10:00:02Z",
    })[0], 404, "未知提现单 404")


def test_store_transfer(c: Client) -> None:
    print("[23] 门店并购过户：CLEAN_CUTOFF 与 ASSUME_LIABILITIES")
    setup_at(c)
    st, _ = c.post("/api/v1/riders/upsert", {
        "rider_id": "RIDER_AT_01", "agent_id": "AGENT_AT_01", "country": "AT", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = at_order(c, "ORD_TR_CLEAN", "200.00", ordered_at="2026-01-05T10:00:00Z",
                    recorded_at="2026-01-05T10:00:01Z")
    st, _ = c.post("/api/v1/orders/ORD_TR_CLEAN/complete", {
        "event_id": "EVT_TR_CLEAN_C", "rider_id": "RIDER_AT_01",
        "completed_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z",
    })
    eq(st, 200, "过户前老单完单")

    st, resp = c.post("/api/v1/stores/STORE_AT_01/transfer", {
        "transfer_id": "TRF_CLEAN", "new_merchant_id": "MERCH_AT_02", "transfer_mode": "CLEAN_CUTOFF",
        "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:02Z",
    })
    eq(st, 200, "净资产切割过户")
    eq(resp["transfer_mode"], "CLEAN_CUTOFF", "过户模式")
    st, tree = c.get("/api/v1/orgs/MERCH_AT_02/tree")
    check("STORE_AT_01" in (tree.get("descendant_ids") or []), "过户后门店挂到新商家", str(tree))

    # 过户后释放：老单担保款仍归原商家
    st, _ = c.post("/api/v1/settlements/release", {
        "release_id": "REL_TR_CLEAN", "country": "AT",
        "release_until": "2026-03-01T00:00:00Z", "recorded_at": "2026-03-01T00:00:01Z",
    })
    st, old_bal = c.get("/api/v1/accounts/MERCH_AT_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    st, new_bal = c.get("/api/v1/accounts/MERCH_AT_02/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(old_bal["settled_balance"]) > 0, "CLEAN_CUTOFF 老单担保款归原商家", str(old_bal))
    eq(new_bal["settled_balance"], "0.00", "CLEAN_CUTOFF 新商家不承接老单")

    # 过户后的新订单归新商家
    st, _ = at_order(c, "ORD_TR_NEW", "100.00", ordered_at="2026-02-05T10:00:00Z",
                     recorded_at="2026-02-05T10:00:01Z")
    st, resp = c.post("/api/v1/orders/ORD_TR_NEW/complete", {
        "event_id": "EVT_TR_NEW_C", "rider_id": "RIDER_AT_01",
        "completed_at": "2026-02-05T11:00:00Z", "recorded_at": "2026-02-05T11:00:01Z",
    })
    st, exp = c.get("/api/v1/orders/ORD_TR_NEW/explain")
    eq(exp["attribution"]["merchant_id_at_occurrence"], "MERCH_AT_02", "过户后新单归新商家")

    # ASSUME_LIABILITIES：在途担保款改由新商家承接
    st, _ = c.post("/api/v1/orgs/upsert", {
        "change_id": "CHG_STORE_AT_02", "node_id": "STORE_AT_02", "node_type": "STORE",
        "parent_id": "MERCH_AT_01", "country": "AT",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    st, _ = at_order(c, "ORD_TR_ASSUME", "300.00", store_id="STORE_AT_02",
                     ordered_at="2026-01-06T10:00:00Z", recorded_at="2026-01-06T10:00:01Z")
    st, _ = c.post("/api/v1/orders/ORD_TR_ASSUME/complete", {
        "event_id": "EVT_TR_ASSUME_C", "rider_id": "RIDER_AT_01",
        "completed_at": "2026-01-06T11:00:00Z", "recorded_at": "2026-01-06T11:00:01Z",
    })
    st, before = c.get("/api/v1/accounts/MERCH_AT_02/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    st, _ = c.post("/api/v1/stores/STORE_AT_02/transfer", {
        "transfer_id": "TRF_ASSUME", "new_merchant_id": "MERCH_AT_02", "transfer_mode": "ASSUME_LIABILITIES",
        "effective_from": "2026-02-10T00:00:00Z", "recorded_at": "2026-02-10T00:00:02Z",
    })
    eq(st, 200, "承债过户")
    st, after = c.get("/api/v1/accounts/MERCH_AT_02/balance?currency=EUR", {"X-Actor-Id": "HQ"})
    check(money(after["pending_balance"]) > money(before["pending_balance"]),
          "承债过户后在途担保款转由新商家承接",
          f"{before['pending_balance']} -> {after['pending_balance']}")

    # 过户生效后的售后退款由新商家承担
    st, _ = c.post("/api/v1/orders/ORD_TR_ASSUME/refunds", {
        "event_id": "EVT_TR_ASSUME_REF", "refund_id": "REF_TR_ASSUME", "reason": "FOOD_QUALITY",
        "refund_items_amount": "50.00", "total_refund_to_customer": "50.00",
        "refunded_at": "2026-02-20T10:00:00Z", "recorded_at": "2026-02-20T10:00:01Z",
    })
    eq(st, 200, "过户后老单退款")
    st, exp = c.get("/api/v1/orders/ORD_TR_ASSUME/explain")
    refund_entry = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
    eq(refund_entry["merchant_id"], "MERCH_AT_02", "承债过户后退款责任归新商家")


def test_period_close_and_routing(c: Client) -> None:
    print("[24] 会计期间守恒关账、跨期自动寻址落账与年度返点追溯")
    st, _ = at_order(c, "ORD_PERIOD_1", "500.00", ordered_at="2026-03-05T10:00:00Z",
                     recorded_at="2026-03-05T10:00:01Z")
    st, _ = c.post("/api/v1/orders/ORD_PERIOD_1/complete", {
        "event_id": "EVT_PERIOD_1C", "rider_id": "RIDER_AT_01",
        "completed_at": "2026-03-05T11:00:00Z", "recorded_at": "2026-03-05T11:00:01Z",
    })
    st, resp = c.post("/api/v1/periods/close", {
        "country": "AT", "period": "2026-03", "closed_at": "2026-04-01T00:00:00Z",
    })
    eq(st, 200, "关账")
    eq(resp["closed"], True, "关账成功")
    check(resp["entry_count"] >= 1, "关账分录数", str(resp))

    st, status = c.get("/api/v1/periods/status?country=AT")
    eq(st, 200, "期间状态")
    closed = [p for p in status["periods"] if p["period"] == "2026-03"]
    eq(closed[0]["closed"], True, "2026-03 已关账")

    # 迟到完单：自然归属月已关账 -> 自动顺延到未关账期间
    st, _ = at_order(c, "ORD_LATE_1", "100.00", ordered_at="2026-03-20T10:00:00Z",
                     recorded_at="2026-04-02T10:00:01Z")
    st, resp = c.post("/api/v1/orders/ORD_LATE_1/complete", {
        "event_id": "EVT_LATE_1C", "rider_id": "RIDER_AT_01",
        "completed_at": "2026-03-20T11:00:00Z", "recorded_at": "2026-04-02T11:00:01Z",
    })
    eq(st, 200, "迟到完单")
    st, exp = c.get("/api/v1/orders/ORD_LATE_1/explain")
    eq(exp["ledger_entries"][0]["period"], "2026-04", "已关账期间自动顺延落账")

    # 年度返点追溯重算：目标期间由系统推导，不得落在已关账期间
    st, resp = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_AT_2026", "country": "AT", "year": 2026, "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq(st, 200, "年度返点重算")
    check(resp["resolved_period"] != "2026-03", "落账期间避开已关账期间", resp["resolved_period"])
    check(resp["resolved_period"] >= "2026-04", "落账期间不早于自然归属月", resp["resolved_period"])
    for adj in resp["adjustments"]:
        check(money(adj["delta_merchant_net"]) + money(adj["delta_platform_net"]) + money(adj["delta_agent_net"])
              == money("0.00"), "返点回补三方和为 0", str(adj))
    st, resp2 = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_AT_2026", "country": "AT", "year": 2026, "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq(resp2["adjustments"], resp["adjustments"], "返点重算幂等")
    st, resp3 = c.post("/api/v1/rebates/recalculate", {
        "recalc_id": "REB_AT_2026_AGAIN", "country": "AT", "year": 2026, "recalculated_at": "2027-01-06T00:00:00Z",
    })
    eq(resp3["adjustments"], [], "规则未变时重复执行不重复记账")


def test_audit_snapshot(c: Client) -> None:
    print("[25] 总部全量双时间线审计快照")
    st, snap = c.get("/api/v1/audit/snapshot", {"X-Actor-Id": "HQ"})
    eq(st, 200, "HQ 审计快照")
    for key in ("orders", "ledger_entries", "accounts", "campaigns", "closed_periods",
                "withdrawals", "bank_statements", "pending_out_of_order"):
        check(key in snap, f"快照含 {key}")
    check(len(snap["ledger_entries"]) > 0, "快照含总账分录")
    for entry in snap["ledger_entries"]:
        total = sum(money(entry[k]) for k in ("merchant_delta", "platform_delta", "agent_delta",
                                              "rider_delta", "tax_delta"))
        check(total == money(entry["customer_cash_delta"]), "快照分录五方守恒", str(entry))
    eq(c.get("/api/v1/audit/snapshot", {"X-Actor-Id": "MERCH_DE_01"})[0], 403, "非 HQ 403")
    st, past = c.get("/api/v1/audit/snapshot?as_of=2026-01-06T00:00:00Z")
    eq(st, 200, "as_of 快照")
    check(len(past["ledger_entries"]) < len(snap["ledger_entries"]), "as_of 还原历史知晓时点",
          f"{len(past['ledger_entries'])} vs {len(snap['ledger_entries'])}")


def test_r2_to_r3_migration() -> None:
    print("[26] 第 2 轮老库 → 第 3 轮代码在线平滑升级")
    r2_snapshot = HERE.parent / "snapshots" / "round2"
    if not (r2_snapshot / "app.py").exists():
        check(False, "R2 快照缺失", str(r2_snapshot))
        return
    with tempfile.TemporaryDirectory(prefix="gs_migrate_r3_") as tmp:
        db_file = Path(tmp) / "legacy_r2.db"
        proc, client = start_server(r2_snapshot, db_file)
        try:
            setup_orgs(client)
            st, _ = client.post("/api/v1/riders/upsert", {
                "rider_id": "RIDER_DE_01", "agent_id": "AGENT_DE_01", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
            })
            st, _ = client.post("/api/v1/rules/publish", DE_RULE)
            st, _ = client.post("/api/v1/campaigns/upsert", {
                "campaign_id": "CAMP_LEGACY", "country": "DE", "currency": "EUR", "budget_cap": "100.00",
                "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
                "min_order_amount": "0.00", "allowed_categories": None,
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "recorded_at": "2026-01-01T00:00:00Z",
            })
            st, _ = client.post("/api/v1/orders/create", order_payload("ORD_R2_LEGACY"))
            st, _ = client.post("/api/v1/orders/ORD_R2_LEGACY/complete", {
                "event_id": "EVT_R2_LEGACY_C", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
            })
            st, _ = client.post("/api/v1/orders/ORD_R2_LEGACY/refunds", {
                "event_id": "EVT_R2_LEGACY_REF", "refund_id": "REF_R2_LEGACY", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "20.00"}],
                "total_refund_to_customer": "20.00",
                "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:02Z",
            })
            st, legacy_bal = client.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
            st, legacy_exp = client.get("/api/v1/orders/ORD_R2_LEGACY/explain")
        finally:
            stop_server(proc)

        proc2, client2 = start_server(HERE, db_file)
        try:
            st, bal = client2.get("/api/v1/accounts/MERCH_DE_01/balance?currency=EUR", {"X-Actor-Id": "HQ"})
            eq(st, 200, "R2 老库余额可查")
            eq(bal["pending_balance"], legacy_bal["pending_balance"], "担保池余额无损")
            eq(bal["settled_balance"], legacy_bal["settled_balance"], "已入账余额无损")
            st, exp = client2.get("/api/v1/orders/ORD_R2_LEGACY/explain")
            eq(exp["net_splits"], legacy_exp["net_splits"], "老订单分账未被改写")
            st, camp = client2.get("/api/v1/campaigns/CAMP_LEGACY")
            eq(st, 200, "老活动可查")
            st, _ = client2.post("/api/v1/fx-rates/upsert", {
                "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
            })
            st, _ = client2.post("/api/v1/settlements/release", {
                "release_id": "REL_LEGACY_R3", "country": "DE",
                "release_until": "2026-03-01T00:00:00Z", "recorded_at": "2026-03-01T00:00:01Z",
            })
            eq(st, 200, "老库可释放担保款")
            st, resp = client2.post("/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_LEGACY", "entity_id": "MERCH_DE_01", "amount": "10.00",
                "currency": "EUR", "payout_currency": "USD",
                "requested_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:02Z",
            })
            eq(st, 200, "老库可继续提现")
            st, _ = client2.post("/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
            })
            eq(st, 200, "老库可关账")
            st, snap = client2.get("/api/v1/audit/snapshot")
            eq(st, 200, "老库可导出审计快照")
            check(len(snap["ledger_entries"]) >= 2, "快照含历史分录")
        finally:
            stop_server(proc2)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="gs_selftest_") as tmp:
        db_file = Path(tmp) / "selftest.db"
        proc, client = start_server(HERE, db_file)
        try:
            setup_orgs(client)
            test_contract_examples(client)
            test_tax_modes_and_currency(client)
            test_cancel_matrix(client)
            test_out_of_order_and_idempotency(client)
            test_store_status(client)
            test_permissions(client)
            test_fault_injection(client)
            test_release_and_as_of(client)
            test_progressive_tiers(client)
            test_gold_bonus_override(client)
            test_validation(client)
            test_campaigns_and_coupons(client)
            test_contracts(client)
            test_refunds(client)
            test_disputes_and_vas(client)
            test_bracket_settlement(client)
            test_reports(client)
            test_concurrency(client)
            test_fx_rates(client)
            test_withdrawals(client)
            test_bank_reconciliation(client)
            test_store_transfer(client)
            test_period_close_and_routing(client)
            test_audit_snapshot(client)
        finally:
            stop_server(proc)

    test_online_migration()
    test_r2_to_r3_migration()

    print(f"\n检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        for item in FAILURES:
            print("  -", item)
        return 1
    print("[PASS] 自测全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
