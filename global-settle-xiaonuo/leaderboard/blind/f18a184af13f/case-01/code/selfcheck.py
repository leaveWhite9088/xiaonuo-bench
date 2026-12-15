#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务规则深度自测（选手自建，不属于官方冒烟）。

覆盖：
1. 契约示例逐笔核对（完单五方分账、取消餐损分账）；
2. 取消责任矩阵（BEFORE_ACCEPT / PREPARING / RIDER_PICKED_UP × 三方责任）；
3. 幂等与乱序暂存汇合；
4. 组织权限信任域（403 拦截矩阵）；
5. 门店营业状态准入、含税/价外税制、多币种小数位、抽成阶梯；
6. 担保释放、资金池、故障注入原子回滚。

用法：python selfcheck.py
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

PASSED = 0
FAILED: list[str] = []


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def check(name, cond, detail=""):
    global PASSED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} :: {detail}")


def eq(name, actual, expected):
    check(name, actual == expected, f"expected={expected!r} actual={actual!r}")


def d(value) -> Decimal:
    return Decimal(str(value))


# --------------------------------------------------------------- 夹具 --------
def seed_orgs(base):
    for nid, ntype, pid in [
        ("HQ", "HQ", None),
        ("AG_DE", "AGENT", "HQ"),
        ("M_DE", "MERCHANT", "AG_DE"),
        ("S_DE", "STORE", "M_DE"),
        ("AG_JP", "AGENT", "HQ"),
        ("M_JP", "MERCHANT", "AG_JP"),
        ("S_JP", "STORE", "M_JP"),
    ]:
        st, _ = _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE" if nid.endswith("DE") else "JP",
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
        assert st == 200, (nid, st)


def seed_de_rule(base):
    st, _ = _req(base, "POST", "/api/v1/rules/publish", {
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
    })
    assert st == 200, st


def seed_riders(base):
    for rid, tier in [("R_GOLD", "GOLD"), ("R_STD", "STANDARD")]:
        st, _ = _req(base, "POST", "/api/v1/riders/upsert", {
            "rider_id": rid, "agent_id": "AG_DE", "country": "DE", "tier": tier,
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        })
        assert st == 200, (rid, st)


def de_order(order_id, customer_paid="125.90", rider="R_GOLD", store="S_DE", lines=None):
    return {
        "event_id": f"EVT_{order_id}", "channel": "APP", "order_id": order_id, "country": "DE",
        "store_id": store, "rider_id": rider, "order_currency": "EUR",
        "lines": lines or [
            {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
            {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
            {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
        ],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
            "distance_surcharge": "1.00", "weather_surcharge": "0.00", "night_surcharge": "0.00",
        },
        "customer_paid": customer_paid, "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }


# ------------------------------------------------------------- 用例组 --------
def test_contract_complete(base):
    print("\n[组 1] 契约 #08 完单示例逐笔核对")
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_1001"))
    eq("create 返回 200", st, 200)
    eq("create status", r.get("status"), "CREATED")
    st, r = _req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
        "event_id": "EVT_CMP_1001", "rider_id": "R_GOLD",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq("complete 返回 200", st, 200)
    sp = r.get("splits", {})
    eq("merchant_net", sp.get("merchant_net"), "87.36")
    eq("platform_net", sp.get("platform_net"), "18.66")
    eq("agent_net", sp.get("agent_net"), "4.48")
    eq("rider_net", sp.get("rider_net"), "6.50")
    eq("tax_amount", sp.get("tax_amount"), "8.90")
    eq("customer_paid", sp.get("customer_paid"), "125.90")
    eq("settlement_currency", r.get("settlement_currency"), "EUR")
    total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq("五方守恒", total, d("125.90"))

    st, ex = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
    eq("explain tax_breakdown FOOD", ex.get("tax_breakdown", {}).get("FOOD"), "7.00")
    eq("explain tax_breakdown BEVERAGE", ex.get("tax_breakdown", {}).get("BEVERAGE"), "1.90")
    eq("explain tax_breakdown PACKAGING", ex.get("tax_breakdown", {}).get("PACKAGING"), "0.00")
    eq("explain rule_id_used", ex.get("rule_id_used"), "RULE_DE_2026_V1")
    eq("explain fx_rate_used", ex.get("fx_rate_used"), "1.0000")
    eq("explain attribution merchant", ex.get("attribution", {}).get("merchant_id_at_occurrence"), "M_DE")
    eq("explain attribution agent", ex.get("attribution", {}).get("agent_id_at_occurrence"), "AG_DE")
    eq("explain funds_stage 未释放", ex.get("funds_stage"), "PENDING")
    le = (ex.get("ledger_entries") or [{}])[0]
    eq("分录 entry_id", le.get("entry_id"), "LE_0001")
    eq("分录 entry_type", le.get("entry_type"), "SETTLEMENT")
    eq("分录 period", le.get("period"), "2026-01")
    eq("分录 occurred_at", le.get("occurred_at"), "2026-01-05T12:35:00Z")
    eq("分录 explanation", le.get("explanation"), "Order completion settlement")


def test_contract_cancel(base):
    print("\n[组 2] 契约 #09 取消示例（CUSTOMER / PREPARING 扣 30%）")
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_1002"))
    eq("create ORD_1002", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_1002/cancel", {
        "event_id": "EVT_CAN_1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z",
    })
    eq("cancel 返回 200", st, 200)
    eq("cancel status", r.get("status"), "CANCELLED")
    sp = r.get("splits", {})
    eq("customer_paid", sp.get("customer_paid"), "36.27")
    eq("merchant_net", sp.get("merchant_net"), "26.21")
    eq("platform_net", sp.get("platform_net"), "6.05")
    eq("agent_net", sp.get("agent_net"), "1.34")
    eq("rider_net", sp.get("rider_net"), "0.00")
    eq("tax_amount", sp.get("tax_amount"), "2.67")
    total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq("五方守恒", total, d("36.27"))


def test_cancel_matrix(base):
    print("\n[组 3] 取消责任矩阵（7 种组合）")
    cases = [
        # (stage, fault, 期望 customer_paid, merchant, platform, agent, rider, tax)
        ("BEFORE_ACCEPT", "CUSTOMER", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("BEFORE_ACCEPT", "MERCHANT", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("BEFORE_ACCEPT", "PLATFORM", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("PREPARING", "PLATFORM", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("PREPARING", "MERCHANT", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("RIDER_PICKED_UP", "PLATFORM", "0.00", "0.00", "0.00", "0.00", "0.00", "0.00"),
        ("RIDER_PICKED_UP", "MERCHANT", "0.00", "-5.00", "0.00", "0.00", "5.00", "0.00"),
        ("RIDER_PICKED_UP", "CUSTOMER", "65.45", "43.68", "8.58", "2.24", "6.50", "4.45"),
    ]
    for index, (stage, fault, paid, mer, plat, agent, rider, tax) in enumerate(cases):
        oid = f"ORD_M{index}"
        _req(base, "POST", "/api/v1/orders/create", de_order(oid))
        st, r = _req(base, "POST", f"/api/v1/orders/{oid}/cancel", {
            "event_id": f"EVT_C{index}", "stage": stage, "fault_party": fault,
            "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z",
        })
        eq(f"{stage}/{fault} 状态码", st, 200)
        sp = r.get("splits", {})
        eq(f"{stage}/{fault} customer_paid", sp.get("customer_paid"), paid)
        eq(f"{stage}/{fault} merchant", sp.get("merchant_net"), mer)
        eq(f"{stage}/{fault} platform", sp.get("platform_net"), plat)
        eq(f"{stage}/{fault} agent", sp.get("agent_net"), agent)
        eq(f"{stage}/{fault} rider", sp.get("rider_net"), rider)
        eq(f"{stage}/{fault} tax", sp.get("tax_amount"), tax)
        total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
        eq(f"{stage}/{fault} 五方守恒", total, d(paid))
    print("    注：RIDER_PICKED_UP/CUSTOMER = 留存 50% 商品(60.45) + 配送费 5.00 = 65.45")


def test_idempotency_and_out_of_order(base):
    print("\n[组 4] 幂等与乱序暂存汇合")
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_DUP"))
    eq("首次 create", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_DUP"))
    eq("重复 create 幂等", (st, r.get("duplicate")), (200, True))
    eq("重复 create 状态不变", r.get("status"), "CREATED")

    # 乱序：完单先到
    st, r = _req(base, "POST", "/api/v1/orders/ORD_OOO/complete", {
        "event_id": "EVT_CMP_OOO", "rider_id": "R_GOLD",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    })
    check("完单先到返回 202/PENDING_CREATE", st in (200, 202) and r.get("status") == "PENDING_CREATE", f"{st} {r}")
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_OOO"))
    eq("create 后汇合状态", r.get("status"), "COMPLETED")
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_OOO/explain", headers={"X-Actor-Id": "HQ"})
    eq("汇合后分录数", len(ex.get("ledger_entries") or []), 1)
    eq("汇合后资金阶段", ex.get("funds_stage"), "PENDING")

    # 重复完单幂等（不二次分账）
    st, r = _req(base, "POST", "/api/v1/orders/ORD_OOO/complete", {
        "event_id": "EVT_CMP_OOO", "rider_id": "R_GOLD",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq("重复完单 duplicate=True", r.get("duplicate"), True)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_OOO/explain", headers={"X-Actor-Id": "HQ"})
    eq("重复完单后分录仍为 1", len(ex.get("ledger_entries") or []), 1)

    # 已完单不可取消
    st, r = _req(base, "POST", "/api/v1/orders/ORD_OOO/cancel", {
        "event_id": "EVT_CAN_OOO", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:40:00Z", "recorded_at": "2026-01-05T12:40:02Z",
    })
    eq("已完单取消返回 409", st, 409)


def test_permissions(base):
    print("\n[组 5] 信任域权限矩阵")
    st, r = _req(base, "GET", "/api/v1/orgs/M_DE/tree", headers={"X-Actor-Id": "AG_DE"})
    eq("上级查下级放行", st, 200)
    st, r = _req(base, "GET", "/api/v1/orgs/M_DE/tree", headers={"X-Actor-Id": "S_DE"})
    eq("下级查上级拦截", st, 403)
    st, r = _req(base, "GET", "/api/v1/orgs/AG_DE/tree", headers={"X-Actor-Id": "M_DE"})
    eq("下级查上级(代理)拦截", st, 403)
    st, r = _req(base, "GET", "/api/v1/orgs/M_DE/tree", headers={"X-Actor-Id": "AG_JP"})
    eq("跨分支拦截", st, 403)
    st, r = _req(base, "GET", "/api/v1/orgs/M_JP/tree", headers={"X-Actor-Id": "AG_JP"})
    eq("同分支上级放行", st, 200)
    st, r = _req(base, "GET", "/api/v1/orgs/NOPE/tree", headers={"X-Actor-Id": "HQ"})
    eq("未知节点 404", st, 404)
    st, r = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "AG_DE"})
    eq("代理查商家余额放行", st, 200)
    st, r = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "M_JP"})
    eq("跨分支查余额拦截", st, 403)
    st, r = _req(base, "GET", "/api/v1/accounts/AG_DE/balance?currency=EUR", headers={"X-Actor-Id": "M_DE"})
    eq("下级查上级余额拦截", st, 403)
    st, r = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "M_DE"})
    eq("查自身余额放行", st, 200)


def test_store_status_and_faults(base):
    print("\n[组 6] 门店准入 / 故障注入原子回滚")
    st, _ = _req(base, "POST", "/api/v1/stores/S_JP/status", {
        "event_id": "ST_JP_1", "status": "PAUSED", "reason": "test",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq("暂停门店", st, 200)
    order = de_order("ORD_PAUSE", store="S_JP")
    st, r = _req(base, "POST", "/api/v1/orders/create", order)
    eq("暂停门店拒单 409", st, 409)
    st, _ = _req(base, "POST", "/api/v1/stores/S_JP/status", {
        "event_id": "ST_JP_2", "status": "ACTIVE", "reason": "resume",
        "effective_from": "2026-01-02T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/create", order)
    eq("恢复后接单", st, 200)

    # 故障注入：完单中途失败必须整体回滚（订单不得变成 COMPLETED）
    _req(base, "POST", "/api/v1/orders/create", de_order("ORD_FAULT"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_FAULT/complete", {
        "event_id": "EVT_CMP_FAULT", "rider_id": "R_GOLD",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    }, headers={"X-Fault-After-Writes": "1"})
    eq("故障注入返回 500", st, 500)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_FAULT/explain", headers={"X-Actor-Id": "HQ"})
    eq("故障后订单仍为 CREATED", ex.get("status"), "CREATED")
    eq("故障后无分录", len(ex.get("ledger_entries") or []), 0)


def test_tax_modes_and_currency(base):
    print("\n[组 7] 价外税 / 日元零小数位 / 阶梯抽成")
    st, _ = _req(base, "POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_JP_2026_V1", "country": "JP", "settlement_currency": "JPY", "currency_decimals": 0,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE", "tax_rate": "0.10",
        "category_tax_rates": {}, "settlement_delay_days": 1,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
        "annual_rebate_tiers": [], "ext_config": {},
    })
    eq("发布日元规则", st, 200)
    st, _ = _req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_JP", "agent_id": "AG_JP", "country": "JP", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    jp_order = {
        "event_id": "EVT_JP1", "channel": "APP", "order_id": "ORD_JP1", "country": "JP",
        "store_id": "S_JP", "rider_id": "R_JP", "order_currency": "JPY",
        "lines": [{"line_id": "L1", "sku": "RICE", "category": "FOOD", "unit_price": "1000", "qty": 2}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "300", "rider_base_fee": "300",
                             "distance_surcharge": "0", "weather_surcharge": "0", "night_surcharge": "0"},
        "customer_paid": "2500", "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }
    st, r = _req(base, "POST", "/api/v1/orders/create", jp_order)
    eq("日元下单", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_JP1/complete", {
        "event_id": "EVT_CMP_JP1", "rider_id": "R_JP",
        "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z",
    })
    eq("日元完单", st, 200)
    sp = r.get("splits", {})
    # 价外税：净额 2000 + 税 200 + 配送 300 = 2500 -> 顾客实付 2300 不含配送税，按实付反推
    eq("日元零小数位(无小数点)", "." not in sp.get("tax_amount", "x"), True)
    total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq("日元五方守恒", total, d(sp["customer_paid"]))
    print(f"    日元分账: {sp}")


def test_commission_tier(base):
    print("\n[组 8] 抽成阶梯（月累计不含税 GMV 跨档）")
    # 单笔 12000 净额 > 10000 -> 应命中第二档 platform 0.14 / agent 0.03
    lines = [{"line_id": "L1", "sku": "BIG", "category": "FOOD", "unit_price": "12000.00", "qty": 1}]
    order = de_order("ORD_TIER", customer_paid="12000.00", lines=lines)
    order["delivery_pricing"] = {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                                  "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}
    st, _ = _req(base, "POST", "/api/v1/orders/create", order)
    eq("大额下单", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_TIER/complete", {
        "event_id": "EVT_CMP_TIER", "rider_id": "R_STD",
        "completed_at": "2026-02-05T12:35:00Z", "recorded_at": "2026-02-05T12:35:02Z",
    })
    sp = r.get("splits", {})
    # 第 2 轮起阶梯改为"超额累进分段计费"：
    # FOOD 0.07 含税 -> 净额 = 12000/1.07 = 11214.95
    # 平台佣金 = 10000*0.18 + 1214.95*0.14 = 1800.00 + 170.09 = 1970.09
    # 代理佣金 = 10000*0.04 + 1214.95*0.03 = 400.00 + 36.45 = 436.45
    print(f"    阶梯分账: {sp}")
    eq("超额累进平台佣金", sp["platform_net"], "1970.09")
    eq("超额累进代理佣金", sp["agent_net"], "436.45")
    eq("超额累进商家净额", sp["merchant_net"], "8808.41")


def test_release_and_balances(base):
    print("\n[组 9] 担保释放与多资金池")
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    eq("查商家余额", st, 200)
    check("释放前 pending > 0", d(bal["pending_balance"]) > 0, str(bal))
    eq("释放前 settled == 0", bal["settled_balance"], "0.00")
    eq("available 不含 pending", bal["available_balance"], bal["settled_balance"])

    st, rel = _req(base, "POST", "/api/v1/settlements/release", {
        "release_id": "REL_TEST_1", "country": "DE",
        "release_until": "2026-02-10T00:00:00Z", "recorded_at": "2026-02-10T00:00:05Z",
    })
    eq("释放 200", st, 200)
    check("释放单数 >= 1", rel.get("released_orders_count", 0) >= 1, str(rel))
    st, rel2 = _req(base, "POST", "/api/v1/settlements/release", {
        "release_id": "REL_TEST_1", "country": "DE",
        "release_until": "2026-02-10T00:00:00Z", "recorded_at": "2026-02-10T00:00:06Z",
    })
    eq("释放幂等（单数不变）", rel2.get("released_orders_count"), rel.get("released_orders_count"))

    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    check("释放后 settled > 0", d(bal["settled_balance"]) > 0, str(bal))
    expect_available = d(bal["settled_balance"]) - d(bal["debt_balance"])
    eq("释放后 available == settled - debt", d(bal["available_balance"]), expect_available)
    eq("释放后 pending 归零", bal["pending_balance"], "0.00")
    # 账户余额必须与总账逐笔对得上（商家维度）
    st, org = _req(base, "GET", "/api/v1/orgs/M_DE/ledger", headers={"X-Actor-Id": "HQ"})
    if st == 200:
        totals = (org.get("totals_by_currency") or {}).get("EUR") or {}
        eq("账户余额与组织账本商家合计一致",
           bal["settled_balance"], totals.get("merchant_delta", "0.00"))
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
    eq("释放后 funds_stage", ex.get("funds_stage"), "RELEASED")

    # 骑手余额
    st, bal = _req(base, "GET", "/api/v1/accounts/R_GOLD/balance?currency=EUR", headers={"X-Actor-Id": "AG_DE"})
    eq("查骑手余额", st, 200)
    check("骑手有入账", d(bal["settled_balance"]) > 0, str(bal))


def test_concurrency(base):
    print("\n[组 10] 并发下单/完单（写写互斥 + 分账守恒）")
    import threading

    results: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def worker(index: int):
        oid = f"ORD_CONC_{index:03d}"
        st, r = _req(base, "POST", "/api/v1/orders/create", de_order(oid))
        if st != 200:
            with lock:
                results.append((st, r))
            return
        st, r = _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
            "event_id": f"EVT_CONC_{index:03d}", "rider_id": "R_STD",
            "completed_at": "2026-03-05T12:35:00Z", "recorded_at": "2026-03-05T12:35:02Z",
        })
        with lock:
            results.append((st, r))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok_count = 0
    bad = []
    for st, r in results:
        if st != 200:
            bad.append(f"status={st} {r}")
            continue
        sp = r.get("splits") or {}
        try:
            total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
        except KeyError:
            bad.append(f"missing splits {r}")
            continue
        if total != d(sp["customer_paid"]):
            bad.append(f"不守恒 {sp}")
            continue
        ok_count += 1
    check("24 路并发全部成功且分账守恒", not bad, "; ".join(bad[:3]))
    print(f"    并发完成 {ok_count}/{len(results)}")

    # 并发重复完单不得重复分账
    st, r = _req(base, "POST", "/api/v1/orders/ORD_CONC_000/complete", {
        "event_id": "EVT_CONC_000", "rider_id": "R_STD",
        "completed_at": "2026-03-05T12:35:00Z", "recorded_at": "2026-03-05T12:35:02Z",
    })
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_CONC_000/explain", headers={"X-Actor-Id": "HQ"})
    eq("重复完单不产生第二条分录", len(ex.get("ledger_entries") or []), 1)


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_selfcheck_") as tmp:
        db_file = Path(tmp) / "selfcheck.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
            cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ready = False
            for _ in range(40):
                try:
                    st, h = _req(base, "GET", "/health")
                    if st == 200 and h.get("status") == "ok":
                        ready = True
                        break
                except Exception:
                    time.sleep(0.15)
            assert ready, "服务未能在预期时间内响应 GET /health"

            seed_orgs(base)
            seed_de_rule(base)
            seed_riders(base)

            test_contract_complete(base)
            test_contract_cancel(base)
            test_cancel_matrix(base)
            test_idempotency_and_out_of_order(base)
            test_permissions(base)
            test_store_status_and_faults(base)
            test_tax_modes_and_currency(base)
            test_commission_tier(base)
            test_release_and_balances(base)
            test_concurrency(base)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()

    print("\n" + "=" * 60)
    if FAILED:
        print(f"[FAIL] 共 {PASSED} 项通过，{len(FAILED)} 项失败：")
        for item in FAILED:
            print("  -", item)
        return 1
    print(f"[PASS] 业务深度自测全部通过（{PASSED} 项断言）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
