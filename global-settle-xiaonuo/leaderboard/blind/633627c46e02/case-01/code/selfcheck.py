#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手自编边界自测（Round 1）：契约样例数字复算、四形态取消、乱序汇合、
幂等重放、越权拦截、价外税、JPY 零位小数、阶梯换档与中途故障原子回滚。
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
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
CHECKS = {"pass": 0, "fail": 0}


def ok(cond: bool, label: str, extra="") -> None:
    if cond:
        CHECKS["pass"] += 1
        print(f"  [ok] {label}")
    else:
        CHECKS["fail"] += 1
        print(f"  [FAIL] {label} {extra}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data,
                               headers={"Content-Type": "application/json", **(headers or {})},
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def five_party_sum(sp: dict) -> Decimal:
    return sum(Decimal(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))


ORG = [
    ("HQ", "HQ", None), ("AG_DE", "AGENT", "HQ"), ("M_DE", "MERCHANT", "AG_DE"), ("S_DE", "STORE", "M_DE"),
    ("AG_SG", "AGENT", "HQ"), ("M_SG", "MERCHANT", "AG_SG"), ("S_SG", "STORE", "M_SG"),
    ("AG_JP", "AGENT", "HQ"), ("M_JP", "MERCHANT", "AG_JP"), ("S_JP", "STORE", "M_JP"),
    ("AG_X", "AGENT", "HQ"), ("M_X", "MERCHANT", "AG_X"), ("S_X", "STORE", "M_X"),
]
RULE_DE = {
    "rule_id": "RULE_DE_V1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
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
RULE_SG = {
    "rule_id": "RULE_SG_V1", "country": "SG", "settlement_currency": "SGD", "currency_decimals": 2,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
    "tax_mode": "EXCLUSIVE", "default_tax_rate": "0.09",
    "category_tax_rates": {"FOOD": "0.09", "PACKAGING": "0.00"},
    "settlement_delay_days": 2, "commission_tiers": [
        {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.20", "agent_rate": "0.05"}],
    "annual_rebate_tiers": [], "ext_config": {},
}
RULE_JP = {
    "rule_id": "RULE_JP_V1", "country": "JP", "settlement_currency": "JPY", "currency_decimals": 0,
    "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
    "tax_mode": "INCLUSIVE", "default_tax_rate": "0.10", "category_tax_rates": {"FOOD": "0.08"},
    "settlement_delay_days": 1, "commission_tiers": [
        {"min_gmv": "0", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.03"}],
    "annual_rebate_tiers": [], "ext_config": {},
}
CART = [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
]
DELIVERY = {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "1.00",
            "weather_surcharge": "0.00", "night_surcharge": "0.00"}


def order_payload(oid, country, store, rider, ccy, lines, paid, delivery=None, at="2026-01-05T12:00:00Z",
                  tax_charged=None):
    return {
        "event_id": f"EV_{oid}", "channel": "APP", "order_id": oid, "country": country,
        "store_id": store, "rider_id": rider, "order_currency": ccy, "lines": lines,
        "tax_charged": tax_charged, "coupons": [], "delivery_pricing": delivery or DELIVERY,
        "customer_paid": paid, "fx_rate": None, "ordered_at": at,
        "recorded_at": at.replace("T12", "T12").replace("00Z", "02Z"),
    }


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r1_self_") as tmp:
        db_file = Path(tmp) / "self.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port),
             "--db", str(db_file)], cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(35):
                try:
                    st, _ = _req(base, "GET", "/health")
                    if st == 200:
                        break
                except Exception:
                    time.sleep(0.15)

            for nid, ntype, pid in ORG:
                st, r = _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": nid.split("_")[-1] if nid != "HQ" else "DE",
                    "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
                    "metadata": {}})
                ok(st == 200, f"org upsert {nid}")
            _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_GOLD", "agent_id": "AG_DE", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            for rule in (RULE_DE, RULE_SG, RULE_JP):
                st, _ = _req(base, "POST", "/api/v1/rules/publish", rule)
                ok(st == 200, f"rule publish {rule['rule_id']}")

            # ---- 1. CONTRACT 样例数字复算：ORD_1001 完单（INCLUSIVE + 金牌 + 补贴） ----
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_1001", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90"))
            ok(st == 200 and r["status"] == "CREATED", "ORD_1001 create")
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EV_C1001", "rider_id": "R_GOLD",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            sp = r.get("splits", {})
            ok(st == 200 and sp.get("merchant_net") == "87.36" and sp.get("platform_net") == "18.66"
               and sp.get("agent_net") == "4.48" and sp.get("rider_net") == "6.50"
               and sp.get("tax_amount") == "8.90", "ORD_1001 splits == CONTRACT 样例", str(sp))
            ok(five_party_sum(sp) == Decimal(sp.get("customer_paid", "0")), "ORD_1001 五方守恒")
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
            ok(st == 200 and exp["tax_breakdown"] == {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"},
               "ORD_1001 tax_breakdown", str(exp.get("tax_breakdown")))
            ok(exp["ledger_entries"][0]["entry_id"] == "LE_0001"
               and exp["ledger_entries"][0]["entry_type"] == "SETTLEMENT"
               and exp["attribution"]["merchant_id_at_occurrence"] == "M_DE",
               "ORD_1001 ledger/attribution")

            # ---- 2. 取消四形态 ----
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_1002", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1002/cancel", {
                "event_id": "EV_CAN1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z"})
            sp = r.get("splits", {})
            ok(r.get("status") == "CANCELLED" and sp.get("customer_paid") == "36.27"
               and sp.get("merchant_net") == "26.21" and sp.get("platform_net") == "6.05"
               and sp.get("agent_net") == "1.34" and sp.get("rider_net") == "0.00"
               and sp.get("tax_amount") == "2.67", "CUSTOMER/PREPARING == CONTRACT 样例", str(sp))
            ok(five_party_sum(sp) == Decimal("36.27"), "PREPARING 五方守恒")

            _req(base, "POST", "/api/v1/orders/create",
                 order_payload("ORD_1003", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1003/cancel", {
                "event_id": "EV_CAN1003", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T12:20:00Z", "recorded_at": "2026-01-05T12:20:02Z"})
            sp = r.get("splits", {})
            # 留存 60.45（含税）+ 配送费 5.00；税 FOOD 32.1*... -> 30% -> 50%: tax=4.45
            ok(sp.get("customer_paid") == "65.45" and sp.get("rider_net") == "6.50"
               and sp.get("tax_amount") == "4.45" and sp.get("platform_net") == "8.58",
               "CUSTOMER/RIDER_PICKED_UP 50%+配送不退", str(sp))
            ok(five_party_sum(sp) == Decimal("65.45"), "RIDER_PICKED_UP 五方守恒")

            _req(base, "POST", "/api/v1/orders/create",
                 order_payload("ORD_1004", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1004/cancel", {
                "event_id": "EV_CAN1004", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT",
                "cancelled_at": "2026-01-05T12:25:00Z", "recorded_at": "2026-01-05T12:25:02Z"})
            sp = r.get("splits", {})
            ok(sp.get("merchant_net") == "-5.00" and sp.get("rider_net") == "5.00"
               and five_party_sum(sp) == 0, "MERCHANT/RIDER_PICKED_UP 空跑费商家赔", str(sp))

            _req(base, "POST", "/api/v1/orders/create",
                 order_payload("ORD_1005", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1005/cancel", {
                "event_id": "EV_CAN1005", "stage": "RIDER_PICKED_UP", "fault_party": "PLATFORM",
                "cancelled_at": "2026-01-05T12:30:00Z", "recorded_at": "2026-01-05T12:30:02Z"})
            sp = r.get("splits", {})
            ok(all(Decimal(sp[k]) == 0 for k in sp), "PLATFORM 全额退款五方全零", str(sp))

            # 已完单不可取消
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1001/cancel", {
                "event_id": "EV_CAN1001X", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T13:00:00Z", "recorded_at": "2026-01-05T13:00:02Z"})
            ok(st == 409, "已完单再取消 -> 409", str(st))

            # ---- 3. 乱序 + 幂等 ----
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1006/complete", {
                "event_id": "EV_C1006", "rider_id": "R_GOLD",
                "completed_at": "2026-01-05T13:35:00Z", "recorded_at": "2026-01-05T13:35:02Z"})
            ok(st in (200, 202) and r.get("status") == "PENDING_CREATE", "complete 先到暂存", str(r))
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_1006", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90",
                                       at="2026-01-05T13:00:00Z"))
            ok(st == 200 and r["status"] == "COMPLETED", "create 汇合自动完单", str(r))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1006/complete", {
                "event_id": "EV_C1006", "rider_id": "R_GOLD",
                "completed_at": "2026-01-05T13:35:00Z", "recorded_at": "2026-01-05T13:35:02Z"})
            ok(st == 200 and r.get("duplicate") is True, "重复 complete 事件幂等重放", str(r))
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_1006", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90",
                                       at="2026-01-05T13:00:00Z"))
            ok(st == 200 and r.get("duplicate") is True and r["status"] == "COMPLETED",
               "重复 create 同单幂等", str(r))

            # ---- 4. 权限 ----
            st, r = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "S_X"})
            ok(st == 403 and r.get("error") == "FORBIDDEN", "跨分支 explain -> 403")
            st, r = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "S_DE"})
            ok(st == 200, "门店自身可查本店订单")
            st, r = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR",
                         headers={"X-Actor-Id": "S_DE"})
            ok(st == 403, "下级查上级账户 -> 403")
            st, r = _req(base, "GET", "/api/v1/orgs/M_DE/tree", headers={"X-Actor-Id": "M_SG"})
            ok(st == 403, "同级互看组织树 -> 403")
            st, r = _req(base, "GET", "/api/v1/orders/NOPE/explain", headers={"X-Actor-Id": "HQ"})
            ok(st == 404, "未知订单 -> 404")

            # ---- 5. 门店状态拒单 ----
            _req(base, "POST", "/api/v1/stores/S_DE/status", {
                "event_id": "ST_PAUSE", "status": "PAUSED", "reason": "maintenance",
                "effective_from": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:00Z"})
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_1007", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90",
                                       at="2026-01-07T12:00:00Z"))
            ok(st == 409, "PAUSED 门店拒单 -> 409", str((st, r)))
            _req(base, "POST", "/api/v1/stores/S_DE/status", {
                "event_id": "ST_RESUME", "status": "ACTIVE", "reason": "back",
                "effective_from": "2026-01-08T00:00:00Z", "recorded_at": "2026-01-08T00:00:00Z"})

            # ---- 6. 价外税（显式与隐式 tax_charged） ----
            sg_cart = [{"line_id": "L1", "sku": "CHICKEN", "category": "FOOD", "unit_price": "20.00", "qty": 2},
                       {"line_id": "L2", "sku": "BAG", "category": "PACKAGING", "unit_price": "1.00", "qty": 2}]
            _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_STD", "agent_id": "AG_SG", "country": "SG", "tier": "STANDARD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_SG1", "SG", "S_SG", "R_STD", "SGD", sg_cart, "46.80",
                                       delivery={"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                                                 "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                                 "night_surcharge": "0.00"},
                                       tax_charged=None, at="2026-01-05T08:00:00Z"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_SG1/complete", {
                "event_id": "EV_C_SG1", "rider_id": "R_STD",
                "completed_at": "2026-01-05T08:30:00Z", "recorded_at": "2026-01-05T08:30:02Z"})
            sp = r.get("splits", {})
            # 40.00 FOOD + 2.00 PACK + 3.60 税(9% 仅 FOOD) + 4.00 配送 = 49.60
            ok(sp.get("tax_amount") == "3.60" and five_party_sum(sp) == Decimal(sp["customer_paid"]),
               "EXCLUSIVE 隐式税 9%", str(sp))

            # ---- 7. JPY 零位小数 ----
            jp_cart = [{"line_id": "L1", "sku": "RAMEN", "category": "FOOD", "unit_price": "1080", "qty": 1}]
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_JP1", "JP", "S_JP", "R_STD", "JPY", jp_cart, "1110",
                                       delivery={"customer_delivery_fee": "30", "rider_base_fee": "30",
                                                 "distance_surcharge": "0", "weather_surcharge": "0",
                                                 "night_surcharge": "0"}, at="2026-01-05T09:00:00Z"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_JP1/complete", {
                "event_id": "EV_C_JP1", "rider_id": "R_STD",
                "completed_at": "2026-01-05T09:20:00Z", "recorded_at": "2026-01-05T09:20:02Z"})
            sp = r.get("splits", {})
            ok(all("." not in sp[k] for k in sp), "JPY 零位小数无小数点", str(sp))
            ok(Decimal(sp["tax_amount"]) == 80 and five_party_sum(sp) == Decimal(sp["customer_paid"]),
               "JPY 含税剥离 1080*0.08/1.08=80", str(sp))

            # ---- 8. 阶梯换档（当月累计破 10000 降档） ----
            big_cart = [{"line_id": "L1", "sku": "CATER", "category": "FOOD", "unit_price": "6000.00", "qty": 1}]
            for i in range(2):
                oid = f"ORD_BIG{i}"
                _req(base, "POST", "/api/v1/orders/create",
                     order_payload(oid, "DE", "S_DE", "R_GOLD", "EUR", big_cart, "6005.00",
                                   delivery={"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                                             "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                             "night_surcharge": "0.00"},
                                   at=f"2026-02-0{i+1}T12:00:00Z"))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_BIG0/complete", {
                "event_id": "EV_C_BIG0", "rider_id": "R_GOLD",
                "completed_at": "2026-02-01T13:00:00Z", "recorded_at": "2026-02-01T13:00:02Z"})
            sp0 = r.get("splits", {})
            ok(Decimal(sp0["platform_net"]) == Decimal(sp0["agent_net"]) * 4 + Decimal("5.50") - Decimal("5.00")
               or Decimal(sp0["platform_net"]) == Decimal("1008.85"),
               "BIG0 18% 档", str(sp0))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_BIG1/complete", {
                "event_id": "EV_C_BIG1", "rider_id": "R_GOLD",
                "completed_at": "2026-02-02T13:00:00Z", "recorded_at": "2026-02-02T13:00:02Z"})
            sp1 = r.get("splits", {})
            # BIG0 net=5607.48；累计 11214.96 > 10000 -> 14%/3%
            # R2 起超额累进：5607.48 中前 4392.52@18%+4%、后 1214.96@14%+3%
            ok(Decimal(sp1["agent_net"]) == Decimal("212.15"), "BIG1 累进 4%+3% 分段", str(sp1))
            ok(five_party_sum(sp1) == Decimal(sp1["customer_paid"]), "BIG1 守恒")

            # ---- 9. 释放与余额 ----
            st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_DE"})
            ok(Decimal(bal["pending_balance"]) > 0 and Decimal(bal["available_balance"]) == 0,
               "释放前 pending>0 且 available=0", str(bal))
            st, rel = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_SELF_1", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:05Z"})
            ok(st == 200 and rel.get("released_orders_count", 0) >= 3, "release DE 一月单", str(rel))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_DE"})
            ok(Decimal(bal["settled_balance"]) > 0 and Decimal(bal["pending_balance"]) >= 0,
               "释放后 settled>0", str(bal))
            st, rel2 = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_SELF_1", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:05Z"})
            ok(rel2.get("released_orders_count") == rel.get("released_orders_count"),
               "release 幂等", str(rel2))

            # ---- 10. 中途故障注入原子回滚 ----
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_FAULT", "DE", "S_DE", "R_GOLD", "EUR", CART, "125.90",
                                       at="2026-01-09T12:00:00Z"))
            ok(st == 200, "FAULT 单 create")
            st, r = _req(base, "POST", "/api/v1/orders/ORD_FAULT/complete", {
                "event_id": "EV_C_FAULT", "rider_id": "R_GOLD",
                "completed_at": "2026-01-09T12:35:00Z", "recorded_at": "2026-01-09T12:35:02Z"},
                         headers={"X-Fault-After-Writes": "1"})
            ok(st == 500 and r.get("error") == "FAULT_INJECTED", "注入后 500", str((st, r)))
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_FAULT/explain", headers={"X-Actor-Id": "HQ"})
            ok(st == 200 and exp["status"] == "CREATED" and not exp["ledger_entries"],
               "回滚后订单仍 CREATED 无分录", str((exp.get("status"), exp.get("ledger_entries"))))
            st, r = _req(base, "POST", "/api/v1/orders/ORD_FAULT/complete", {
                "event_id": "EV_C_FAULT2", "rider_id": "R_GOLD",
                "completed_at": "2026-01-09T12:35:00Z", "recorded_at": "2026-01-09T12:35:02Z"})
            ok(st == 200 and five_party_sum(r["splits"]) == Decimal(r["splits"]["customer_paid"]),
               "故障恢复后可正常完单", str(r.get("status")))

            # ---- 11. 非法金额 400 ----
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_BAD", "DE", "S_DE", "R_GOLD", "EUR", CART, "abc"))
            ok(st == 400, "非法金额 -> 400", str((st, r)))
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order_payload("ORD_BAD2", "DE", "S_DE", "R_GOLD", "EUR",
                                       [{"line_id": "L1", "category": "FOOD", "unit_price": "1.00", "qty": 0}],
                                       "6.00"))
            ok(st == 400, "qty=0 -> 400", str((st, r)))

            print(f"\n[SELF] pass={CHECKS['pass']} fail={CHECKS['fail']}")
            return 0 if CHECKS["fail"] == 0 else 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
