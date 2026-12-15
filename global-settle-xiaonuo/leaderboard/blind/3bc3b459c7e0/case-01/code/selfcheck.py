#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 1 自编边界自测：契约精确分账、权限、乱序、取消赔付与故障回滚。"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def bootstrap(base):
    for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"),
                            ("AG_2", "AGENT", "HQ"), ("M_1", "MERCHANT", "AG_1"),
                            ("M_2", "MERCHANT", "AG_2"), ("S_1", "STORE", "M_1"),
                            ("S_2", "STORE", "M_2")]:
        st, resp = req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
        assert st == 200, resp
    for rider, agent, tier in [("R_1", "AG_1", "GOLD"), ("R_2", "AG_1", "STANDARD")]:
        st, _ = req(base, "POST", "/api/v1/riders/upsert", {
            "rider_id": rider, "agent_id": agent, "country": "DE", "tier": tier,
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
        assert st == 200
    st, resp = req(base, "POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR",
        "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
        "settlement_delay_days": 3,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
        "annual_rebate_tiers": [], "ext_config": {}})
    assert st == 200, resp


LINES = [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
]
DELIVERY = {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
            "distance_surcharge": "1.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}


def order_body(order_id, event_id, lines=None, delivery=None, paid="125.90", ordered_at="2026-01-05T12:00:00Z"):
    return {"event_id": event_id, "channel": "APP", "order_id": order_id, "country": "DE",
            "store_id": "S_1", "rider_id": "R_1", "order_currency": "EUR",
            "lines": lines or LINES, "tax_charged": None, "coupons": [],
            "delivery_pricing": delivery or DELIVERY, "customer_paid": paid, "fx_rate": None,
            "ordered_at": ordered_at, "recorded_at": ordered_at}


def check_splits(splits, expected):
    for key, val in expected.items():
        assert Decimal(splits[key]) == Decimal(val), f"{key}: {splits[key]} != {val} ({splits})"
    total = sum(Decimal(splits[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    assert total == Decimal(splits["customer_paid"]), f"不守恒: {splits}"


def main() -> int:
    port = free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r1_self_") as tmp:
        proc = subprocess.Popen([sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
                                 "--port", str(port), "--db", str(Path(tmp) / "t.db")],
                                cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(40):
                try:
                    st, _ = req(base, "GET", "/health")
                    if st == 200:
                        break
                except Exception:
                    time.sleep(0.15)
            else:
                raise AssertionError("服务启动失败")

            bootstrap(base)

            # 1) 契约 #08 示例精确复核
            st, r = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1001", "EVT_1001"))
            assert st == 200 and r["status"] == "CREATED", r
            st, r = req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EVT_CMP_1001", "rider_id": "R_1",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            assert st == 200, r
            check_splits(r["splits"], {"customer_paid": "125.90", "merchant_net": "87.36",
                                       "platform_net": "18.66", "agent_net": "4.48",
                                       "rider_net": "6.50", "tax_amount": "8.90"})
            print("[PASS] 契约示例分账精确匹配")

            # 2) 幂等重复推送
            st, r2 = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1001", "EVT_1001"))
            assert st == 200 and r2["duplicate"] is True, r2
            st, r2 = req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EVT_CMP_1001", "rider_id": "R_1",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            assert st == 200 and r2["duplicate"] is True and r2["splits"]["merchant_net"] == "87.36", r2
            print("[PASS] 订单/事件幂等")

            # 3) 释放前 pending，释放后 settled
            st, bal = req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR", headers={"X-Actor-Id": "M_1"})
            assert st == 200 and bal["pending_balance"] == "87.36" and bal["settled_balance"] == "0.00", bal
            st, rel = req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_1", "country": "DE", "release_until": "2026-01-10T00:00:00Z",
                "recorded_at": "2026-01-10T00:00:05Z"})
            assert st == 200 and rel["released_orders_count"] == 1, rel
            st, bal = req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR", headers={"X-Actor-Id": "M_1"})
            assert bal["pending_balance"] == "0.00" and bal["settled_balance"] == "87.36", bal
            st, exp = req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
            assert st == 200 and exp["funds_stage"] == "RELEASED" and len(exp["ledger_entries"]) == 1, exp
            print("[PASS] T+N 释放与 explain")

            # 4) 顾客 PREPARING 取消 30% 餐损（契约 #09 示例数字）
            st, _ = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1002", "EVT_1002"))
            assert st == 200
            st, r = req(base, "POST", "/api/v1/orders/ORD_1002/cancel", {
                "event_id": "EVT_CAN_1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z"})
            assert st == 200, r
            check_splits(r["splits"], {"customer_paid": "36.27", "merchant_net": "26.21",
                                       "platform_net": "6.05", "agent_net": "1.34",
                                       "rider_net": "0.00", "tax_amount": "2.67"})
            print("[PASS] 契约取消示例精确匹配")

            # 5) 骑手已取餐顾客取消：扣 50% 商品 + 配送费不退，骑手拿全额
            st, _ = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1003", "EVT_1003"))
            st, r = req(base, "POST", "/api/v1/orders/ORD_1003/cancel", {
                "event_id": "EVT_CAN_1003", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T13:00:00Z", "recorded_at": "2026-01-05T13:00:01Z"})
            assert st == 200, r
            check_splits(r["splits"], {"customer_paid": "65.45", "merchant_net": "43.68",
                                       "platform_net": "8.58", "agent_net": "2.24",
                                       "rider_net": "6.50", "tax_amount": "4.45"})
            print("[PASS] 骑手取餐后顾客取消 50% 餐损")

            # 6) 商家责任 + 骑手已取餐：商家赔骑手基础费
            st, _ = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1004", "EVT_1004"))
            st, r = req(base, "POST", "/api/v1/orders/ORD_1004/cancel", {
                "event_id": "EVT_CAN_1004", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT",
                "cancelled_at": "2026-01-05T13:10:00Z", "recorded_at": "2026-01-05T13:10:01Z"})
            assert st == 200, r
            check_splits(r["splits"], {"customer_paid": "0.00", "merchant_net": "-5.00",
                                       "platform_net": "0.00", "agent_net": "0.00",
                                       "rider_net": "5.00", "tax_amount": "0.00"})
            print("[PASS] 商家责任空跑赔付")

            # 7) 乱序：complete 先到，create 后到自动汇合
            st, r = req(base, "POST", "/api/v1/orders/ORD_1005/complete", {
                "event_id": "EVT_CMP_1005", "rider_id": "R_1",
                "completed_at": "2026-01-05T14:30:00Z", "recorded_at": "2026-01-05T14:30:01Z"})
            assert st in (200, 202) and r["status"] == "PENDING_CREATE", r
            st, r = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1005", "EVT_1005",
                                                                           ordered_at="2026-01-05T14:00:00Z"))
            assert st == 200, r
            st, exp = req(base, "GET", "/api/v1/orders/ORD_1005/explain", headers={"X-Actor-Id": "HQ"})
            assert st == 200 and exp["status"] == "COMPLETED", exp
            print("[PASS] 乱序事件暂存汇合")

            # 8) 门店 PAUSED 拒单
            st, _ = req(base, "POST", "/api/v1/stores/S_2/status", {
                "event_id": "ST_1", "status": "PAUSED", "reason": "maint",
                "effective_from": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:00Z"})
            body = order_body("ORD_1006", "EVT_1006", ordered_at="2026-01-06T00:00:00Z", paid="125.90")
            body["store_id"] = "S_2"
            body["rider_id"] = "R_2"
            st, r = req(base, "POST", "/api/v1/orders/create", body)
            assert st == 409, (st, r)
            print("[PASS] 非营业门店拒单")

            # 9) 组织权限
            st, tree = req(base, "GET", "/api/v1/orgs/M_1/tree", headers={"X-Actor-Id": "AG_1"})
            assert st == 200 and "S_1" in tree["descendant_ids"], tree
            st, r = req(base, "GET", "/api/v1/orgs/AG_1/tree", headers={"X-Actor-Id": "M_1"})
            assert st == 403, (st, r)
            st, r = req(base, "GET", "/api/v1/orgs/M_2/tree", headers={"X-Actor-Id": "M_1"})
            assert st == 403, (st, r)
            st, r = req(base, "GET", "/api/v1/accounts/AG_1/balance?currency=EUR", headers={"X-Actor-Id": "M_1"})
            assert st == 403, (st, r)
            print("[PASS] 组织与账户越权拦截")

            # 10) 故障注入：完单中途失败必须整体回滚
            st, _ = req(base, "POST", "/api/v1/orders/create", order_body("ORD_1007", "EVT_1007"))
            st, r = req(base, "POST", "/api/v1/orders/ORD_1007/complete", {
                "event_id": "EVT_CMP_1007", "rider_id": "R_1",
                "completed_at": "2026-01-05T15:00:00Z", "recorded_at": "2026-01-05T15:00:01Z"},
                headers={"X-Fault-After-Writes": "1"})
            assert st == 500 and r.get("error") == "FAULT_INJECTED", (st, r)
            st, exp = req(base, "GET", "/api/v1/orders/ORD_1007/explain", headers={"X-Actor-Id": "HQ"})
            assert st == 200 and exp["status"] == "CREATED" and exp["net_splits"]["merchant_net"] == "0.00", exp
            print("[PASS] 故障注入完整回滚")

            print("[ALL PASS] Round 1 自编边界自测全部通过")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
