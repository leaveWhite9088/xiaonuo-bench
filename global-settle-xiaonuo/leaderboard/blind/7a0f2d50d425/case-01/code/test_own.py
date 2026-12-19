#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自编边界测试（第 1 轮）：合同示例数值、取消责任、乱序暂存、幂等、释放、鉴权、故障回滚。"""
from __future__ import annotations

from pathlib import Path
import json, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

HERE = Path(__file__).resolve().parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


T0 = "2026-01-01T00:00:00Z"


def order(oid, **kw):
    o = {"event_id": "EV_" + oid, "channel": "APP", "order_id": oid, "country": "DE", "store_id": "S1", "rider_id": "R1",
         "order_currency": "EUR",
         "lines": [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": "53.50", "qty": 2},
                   {"line_id": "L2", "sku": "C", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
                   {"line_id": "L3", "sku": "X", "category": "PACKAGING", "unit_price": "2.00", "qty": 1}],
         "tax_charged": None, "coupons": [],
         "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "1.00",
                              "weather_surcharge": "0.00", "night_surcharge": "0.00"},
         "customer_paid": "125.90", "fx_rate": None, "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z"}
    o.update(kw)
    return o


def main():
    port = free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "t.db")
        proc = subprocess.Popen([sys.executable, str(HERE / "app.py"), "--port", str(port), "--db", db], cwd=str(HERE))
        try:
            for _ in range(40):
                try:
                    req(base, "GET", "/health"); break
                except Exception:
                    time.sleep(0.15)
            for nid, nt, pid in [("HQ", "HQ", None), ("AG", "AGENT", "HQ"), ("AG2", "AGENT", "HQ"), ("M1", "MERCHANT", "AG"), ("S1", "STORE", "M1")]:
                assert req(base, "POST", "/api/v1/orgs/upsert", {"change_id": "C" + nid, "node_id": nid, "node_type": nt, "parent_id": pid,
                           "country": "DE", "effective_from": T0, "recorded_at": T0})[0] == 200
            req(base, "POST", "/api/v1/riders/upsert", {"rider_id": "R1", "agent_id": "AG", "country": "DE", "tier": "GOLD", "effective_from": T0, "recorded_at": T0})
            assert req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2, "effective_from": T0,
                "effective_to": None, "published_at": T0, "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
                "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"}, "settlement_delay_days": 3,
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                                     {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
                "annual_rebate_tiers": [], "ext_config": {}})[0] == 200

            # 乱序：complete 先于 create
            st, r = req(base, "POST", "/api/v1/orders/O1/complete", {"event_id": "C1", "rider_id": "R1", "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            assert st in (200, 202) and r["status"] == "PENDING_CREATE", r
            st, r = req(base, "POST", "/api/v1/orders/create", order("O1"))
            assert st == 200 and r["status"] == "COMPLETED", r
            st, r = req(base, "POST", "/api/v1/orders/create", order("O1", event_id="EV_O1_b"))
            assert st == 200 and r["duplicate"] is True
            st, ex = req(base, "GET", "/api/v1/orders/O1/explain")
            assert ex["net_splits"] == {"customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66", "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90"}, ex
            assert ex["tax_breakdown"] == {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"}, ex
            assert ex["funds_stage"] == "PENDING" and ex["ledger_entries"][0]["entry_id"] == "LE_0001"
            # 重复 complete
            st, r = req(base, "POST", "/api/v1/orders/O1/complete", {"event_id": "C1", "completed_at": "2026-01-05T12:35:00Z"})
            assert r["duplicate"] is True and r["splits"]["merchant_net"] == "87.36"
            st, r = req(base, "POST", "/api/v1/orders/O1/cancel", {"event_id": "X", "stage": "PREPARING", "fault_party": "CUSTOMER", "cancelled_at": "2026-01-05T13:00:00Z"})
            assert st == 409, (st, r)

            # 顾客违约取消 PREPARING（示例 36.27）
            req(base, "POST", "/api/v1/orders/create", order("O2", event_id="E2"))
            st, r = req(base, "POST", "/api/v1/orders/O2/cancel", {"event_id": "K2", "stage": "PREPARING", "fault_party": "CUSTOMER", "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z"})
            assert r["splits"] == {"customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05", "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67"}, r
            # 骑手取餐后顾客违约：50% + 配送费全留 + 骑手全额
            req(base, "POST", "/api/v1/orders/create", order("O3", event_id="E3"))
            st, r = req(base, "POST", "/api/v1/orders/O3/cancel", {"event_id": "K3", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER", "cancelled_at": "2026-01-05T12:20:00Z"})
            sp = r["splits"]
            assert sp["rider_net"] == "6.50" and sp["customer_paid"] == "65.45", sp
            tot = sum(float(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
            assert abs(tot - 65.45) < 1e-9
            # 商家责任 + 骑手已取餐
            req(base, "POST", "/api/v1/orders/create", order("O4", event_id="E4"))
            st, r = req(base, "POST", "/api/v1/orders/O4/cancel", {"event_id": "K4", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT", "cancelled_at": "2026-01-05T12:20:00Z"})
            assert r["splits"]["merchant_net"] == "-5.00" and r["splits"]["rider_net"] == "5.00" and r["splits"]["customer_paid"] == "0.00", r
            # cancel 先于 create
            st, r = req(base, "POST", "/api/v1/orders/O5/cancel", {"event_id": "K5", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER", "cancelled_at": "2026-01-05T12:20:00Z"})
            assert r["status"] == "PENDING_CREATE"
            st, r = req(base, "POST", "/api/v1/orders/create", order("O5", event_id="E5"))
            assert r["status"] == "CANCELLED", r

            # 门店暂停拒单
            req(base, "POST", "/api/v1/stores/S1/status", {"event_id": "P1", "status": "PAUSED", "effective_from": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:00Z"})
            st, r = req(base, "POST", "/api/v1/orders/create", order("O6", event_id="E6", ordered_at="2026-01-07T00:00:00Z"))
            assert st == 409, (st, r)
            st, r = req(base, "POST", "/api/v1/orders/create", order("O7", event_id="E7", customer_paid="-1"))
            assert st == 400, (st, r)

            # 鉴权
            assert req(base, "GET", "/api/v1/orgs/M1/tree", headers={"X-Actor-Id": "AG"})[0] == 200
            assert req(base, "GET", "/api/v1/orgs/M1/tree", headers={"X-Actor-Id": "AG2"})[0] == 403
            assert req(base, "GET", "/api/v1/orgs/AG/tree", headers={"X-Actor-Id": "M1"})[0] == 403
            assert req(base, "GET", "/api/v1/orgs/NOPE/tree")[0] == 404
            assert req(base, "GET", "/api/v1/accounts/M1/balance?currency=EUR", headers={"X-Actor-Id": "AG2"})[0] == 403

            # 释放
            st, b = req(base, "GET", "/api/v1/accounts/M1/balance?currency=EUR", headers={"X-Actor-Id": "M1"})
            assert b["pending_balance"] != "0.00" and b["available_balance"] == "0.00", b
            st, r = req(base, "POST", "/api/v1/settlements/release", {"release_id": "RL1", "country": "DE", "release_until": "2026-01-07T00:00:00Z"})
            assert r["released_orders_count"] == 0, r
            st, r = req(base, "POST", "/api/v1/settlements/release", {"release_id": "RL2", "country": "DE", "release_until": "2026-01-09T00:00:00Z"})
            assert r["released_orders_count"] >= 1, r
            st, r2 = req(base, "POST", "/api/v1/settlements/release", {"release_id": "RL2", "country": "DE", "release_until": "2026-01-09T00:00:00Z"})
            assert r2 == r
            st, b = req(base, "GET", "/api/v1/accounts/M1/balance?currency=EUR", headers={"X-Actor-Id": "M1"})
            assert b["pending_balance"] == "0.00" and Decimal_eq(b["settled_balance"], "87.36" ), b

            # 故障回滚
            before = req(base, "GET", "/api/v1/orders/O1/explain")[1]
            req(base, "POST", "/api/v1/orders/create", order("O8", event_id="E8"))
            st, r = req(base, "POST", "/api/v1/orders/O8/complete", {"event_id": "C8", "completed_at": "2026-01-05T13:00:00Z"}, {"X-Fault-After-Writes": "3"})
            assert st == 500
            st, ex = req(base, "GET", "/api/v1/orders/O8/explain")
            assert ex["status"] == "CREATED" and ex["ledger_entries"] == [], ex
            st, r = req(base, "POST", "/api/v1/orders/O8/complete", {"event_id": "C8", "completed_at": "2026-01-05T13:00:00Z"})
            assert st == 200 and r["status"] == "COMPLETED", r
            print("[PASS] round1 own tests")
        finally:
            proc.terminate()
            proc.wait(5)


def Decimal_eq(a, b):
    from decimal import Decimal
    return Decimal(a) >= Decimal(b)


if __name__ == "__main__":
    main()
