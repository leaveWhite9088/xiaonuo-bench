#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 2 轮业务深度自测（联合营销券 / 协议覆盖 / 多次退款 / 争议 / 穿仓 / 报表）。

与 ``selfcheck.py`` 共用测试脚手架。用法：python selfcheck_r2.py
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import selfcheck as sc  # noqa: E402
from selfcheck import check, eq, d, _req, _free_port  # noqa: E402


def seed_r2(base):
    for nid, ntype, pid in [
        ("HQ", "HQ", None),
        ("AG_DE", "AGENT", "HQ"),
        ("M_DE", "MERCHANT", "AG_DE"),
        ("S_DE", "STORE", "M_DE"),
        ("S_DE_2", "STORE", "M_DE"),
    ]:
        st, _ = _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
        assert st == 200, (nid, st)
    for rid, tier in [("R_GOLD", "GOLD"), ("R_STD", "STANDARD")]:
        st, _ = _req(base, "POST", "/api/v1/riders/upsert", {
            "rider_id": rid, "agent_id": "AG_DE", "country": "DE", "tier": tier,
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
        })
        assert st == 200, (rid, st)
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


def de_order(order_id, customer_paid="125.90", coupons=None, lines=None, rider="R_GOLD", store="S_DE"):
    return {
        "event_id": f"EVT_{order_id}", "channel": "APP", "order_id": order_id, "country": "DE",
        "store_id": store, "rider_id": rider, "order_currency": "EUR",
        "lines": lines or [
            {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
            {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
            {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
        ],
        "tax_charged": None, "coupons": coupons or [],
        "delivery_pricing": {
            "customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
            "distance_surcharge": "1.00", "weather_surcharge": "0.00", "night_surcharge": "0.00",
        },
        "customer_paid": customer_paid, "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }


# ------------------------------------------------------- 营销活动与券 --------
def test_campaign_coupon(base):
    print("\n[组 R2-1] 三方联合营销活动池与单次核销券")
    st, r = _req(base, "POST", "/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_DE", "country": "DE", "currency": "EUR", "budget_cap": "50.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "30.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq("创建活动 200", st, 200)
    eq("活动预算上限", r.get("budget_cap"), "50.00")

    st, r = _req(base, "GET", "/api/v1/campaigns/CAMP_DE")
    eq("初始预算占用 0", r.get("budget_used"), "0.00")
    eq("初始剩余预算", r.get("budget_remaining"), "50.00")
    eq("初始订单数", r.get("orders_count"), 0)

    st, r = _req(base, "POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_R2_1", "campaign_id": "CAMP_DE", "discount_amount": "10.00",
        "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    eq("发券 200", st, 200)
    eq("券初始状态", r.get("status"), "ISSUED")

    # 券折扣命中 FOOD 行；平台 60% + 代理 10% = 70% 消耗预算 => 7.00
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_CPN_1", customer_paid="115.90", coupons=[{"coupon_id": "CPN_R2_1"}]))
    eq("用券下单 200", st, 200)
    st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_DE")
    eq("预算占用 = 折扣 * (平台+代理)比例", camp.get("budget_used"), "7.00")
    eq("预算剩余", camp.get("budget_remaining"), "43.00")
    eq("活动订单数", camp.get("orders_count"), 1)

    # 同一张券不可重复使用
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_CPN_2", customer_paid="115.90", coupons=[{"coupon_id": "CPN_R2_1"}]))
    eq("重复核销券被拒 409", st, 409)

    # 预算耗尽必须当场拒单
    st, _ = _req(base, "POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_R2_2", "campaign_id": "CAMP_DE", "discount_amount": "100.00",
        "user_id": "U2", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_CPN_3", customer_paid="25.90", coupons=[{"coupon_id": "CPN_R2_2"}]))
    eq("预算不足拒单 409", st, 409)
    st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_DE")
    eq("拒单后预算不被扣穿", camp.get("budget_used"), "7.00")
    eq("拒单后预算剩余不变", camp.get("budget_remaining"), "43.00")

    # 过期券
    st, _ = _req(base, "POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_R2_EXP", "campaign_id": "CAMP_DE", "discount_amount": "5.00",
        "user_id": "U3", "expires_at": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_CPN_4", customer_paid="120.90", coupons=[{"coupon_id": "CPN_R2_EXP"}]))
    eq("过期券下单被拒 409", st, 409)

    # BEFORE_ACCEPT 无责取消 -> 券退回 + 预算退还
    st, _ = _req(base, "POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_R2_3", "campaign_id": "CAMP_DE", "discount_amount": "10.00",
        "user_id": "U4", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_CPN_5", customer_paid="115.90", coupons=[{"coupon_id": "CPN_R2_3"}]))
    st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_DE")
    used_before = camp.get("budget_used")
    st, r = _req(base, "POST", "/api/v1/orders/ORD_CPN_5/cancel", {
        "event_id": "EVT_CANCEL_CPN5", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-05T12:10:00Z", "recorded_at": "2026-01-05T12:10:02Z",
    })
    eq("BEFORE_ACCEPT 取消 200", st, 200)
    st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_DE")
    check("取消后活动预算已退还", d(camp["budget_used"]) < d(used_before), f"{used_before} -> {camp['budget_used']}")


def test_coupon_allocation(base):
    print("\n[组 R2-2] 多税率品类优惠分摊与尾差闭合")
    # 券仅命中 FOOD 行（2 行 FOOD 合计 107.00），折扣 10.00 分摊到两行
    st, _ = _req(base, "POST", "/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_MULTI", "country": "DE", "currency": "EUR", "budget_cap": "1000.00",
        "platform_ratio": "0.50", "agent_ratio": "0.00", "merchant_ratio": "0.50",
        "min_order_amount": "0.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    st, _ = _req(base, "POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_MULTI", "campaign_id": "CAMP_MULTI", "discount_amount": "10.00",
        "user_id": "U9", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z",
    })
    lines = [
        {"line_id": "A", "sku": "X", "category": "FOOD", "unit_price": "33.33", "qty": 1},
        {"line_id": "B", "sku": "Y", "category": "FOOD", "unit_price": "33.33", "qty": 1},
        {"line_id": "C", "sku": "Z", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    ]
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order(
        "ORD_MULTI", customer_paid="68.56", coupons=[{"coupon_id": "CPN_MULTI"}], lines=lines))
    eq("多税率分摊下单 200", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_MULTI/complete", {
        "event_id": "EVT_CMP_MULTI", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    eq("多税率分摊完单 200", st, 200)
    sp = r.get("splits", {})
    total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq("券订单五方守恒", total, d(sp["customer_paid"]))
    print(f"    券订单分账: {sp}")


def test_contract_override(base):
    print("\n[组 R2-3] 门店/商家协议覆盖优先级")
    for nid, ntype, pid in [("M_DE2", "MERCHANT", "AG_DE"), ("S_DE_3", "STORE", "M_DE2"),
                            ("M_DE3", "MERCHANT", "AG_DE"), ("S_DE_4", "STORE", "M_DE3")]:
        _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
    st, r = _req(base, "POST", "/api/v1/contracts/override", {
        "contract_id": "CTR_M", "target_id": "M_DE3", "target_type": "MERCHANT",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.01"}],
        "settlement_delay_days": 5, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq("商家协议 200", st, 200)
    st, r = _req(base, "POST", "/api/v1/contracts/override", {
        "contract_id": "CTR_S", "target_id": "S_DE_3", "target_type": "STORE",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.05", "agent_rate": "0.00"}],
        "settlement_delay_days": 9, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq("门店协议 200", st, 200)

    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_CTR_STORE", store="S_DE_3"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_CTR_STORE/complete", {
        "event_id": "EVT_CMP_CTR_S", "rider_id": "R_STD",
        "completed_at": "2026-01-07T12:00:00Z", "recorded_at": "2026-01-07T12:00:02Z",
    })
    sp = r.get("splits", {})
    # 门店协议优先：平台 5%（不含税净额 112.00 -> 5.60），骑手配送收入 6.00 需平台补贴 1.00
    eq("门店协议平台佣金(5%)", sp["platform_net"], "4.60")

    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_CTR_MERCH", store="S_DE_4"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_CTR_MERCH/complete", {
        "event_id": "EVT_CMP_CTR_M", "rider_id": "R_STD",
        "completed_at": "2026-01-07T12:00:00Z", "recorded_at": "2026-01-07T12:00:02Z",
    })
    sp = r.get("splits", {})
    # 商家协议：平台 10%（112.00 -> 11.20）扣平台配送补贴 1.00
    eq("商家协议平台佣金(10%)", sp["platform_net"], "10.20")
    eq("商家协议代理佣金(1%)", sp["agent_net"], "1.12")


# ----------------------------------------------------------- 多次退款 --------
def test_refunds(base):
    print("\n[组 R2-4] 多次部分退款与零尾差累计轧差")
    # A) ORDER_ABORTED 部分退款（使用全新商家，保证抽成口径干净）
    for nid, ntype, pid in [("M_REF", "MERCHANT", "AG_DE"), ("S_REF", "STORE", "M_REF")]:
        _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_REF_AB", store="S_REF"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_AB/complete", {
        "event_id": "EVT_CMP_AB", "rider_id": "R_GOLD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    sp = r.get("splits", {})
    eq("基准完单商家净额", sp["merchant_net"], "87.36")
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_AB/refunds", {
        "event_id": "EVT_REF_AB1", "refund_id": "REF_AB_1", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "53.50",
        "refunded_at": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z",
    })
    eq("ORDER_ABORTED 退款 200", st, 200)
    eq("退款状态", r.get("status"), "APPLIED")
    st, lst = _req(base, "GET", "/api/v1/orders/ORD_REF_AB/refunds", headers={"X-Actor-Id": "HQ"})
    eq("退款笔数", lst.get("refund_count"), 1)
    eq("退款合计", lst.get("refunded_total"), "53.50")

    # B) 同一订单继续退剩余商品 -> 累计退满 100%，五方剩余净额精确归零
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_AB/refunds", {
        "event_id": "EVT_REF_AB2", "refund_id": "REF_AB_2", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"},
                         {"line_id": "L2", "refund_amount": "11.90"},
                         {"line_id": "L3", "refund_amount": "2.00"}],
        "refund_delivery_amount": "5.00", "total_refund_to_customer": "72.40",
        "refunded_at": "2026-01-11T00:00:00Z", "recorded_at": "2026-01-11T00:00:02Z",
    })
    eq("二次退款 200", st, 200)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_REF_AB/explain", headers={"X-Actor-Id": "HQ"})
    net = ex.get("net_splits", {})
    eq("退满后商家剩余净额归零", net.get("merchant_net"), "0.00")
    eq("退满后平台剩余净额归零", net.get("platform_net"), "0.00")
    eq("退满后代理剩余净额归零", net.get("agent_net"), "0.00")
    eq("退满后骑手剩余净额归零", net.get("rider_net"), "0.00")
    eq("退满后税款剩余归零", net.get("tax_amount"), "0.00")

    # C) 商家责任售后：骑手配送收入一分不扣
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_REF_FQ", store="S_REF"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_FQ/complete", {
        "event_id": "EVT_CMP_FQ", "rider_id": "R_GOLD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_FQ/refunds", {
        "event_id": "EVT_REF_FQ", "refund_id": "REF_FQ", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "20.00"}],
        "refund_delivery_amount": "5.00", "total_refund_to_customer": "25.00",
        "refunded_at": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z",
    })
    eq("FOOD_QUALITY 退款 200", st, 200)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_REF_FQ/explain", headers={"X-Actor-Id": "HQ"})
    net = ex.get("net_splits", {})
    eq("骑手配送收入未被扣减", net.get("rider_net"), "6.50")
    # 商家承担：退 25.00（含税 20.00 + 运费 5.00）
    # 净额 18.69 + 税 1.31 = 20.00；佣金回冲 20.00/112.00 比例
    print(f"    FOOD_QUALITY 退款后净额: {net}")

    # D) GOODWILL：平台全额承担，商家收入不变
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_REF_GW", store="S_REF"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_GW/complete", {
        "event_id": "EVT_CMP_GW", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    before = r.get("splits", {}).get("merchant_net")
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_GW/refunds", {
        "event_id": "EVT_REF_GW", "refund_id": "REF_GW", "reason": "GOODWILL",
        "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.00",
        "refunded_at": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z",
    })
    eq("GOODWILL 退款 200", st, 200)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_REF_GW/explain", headers={"X-Actor-Id": "HQ"})
    net = ex.get("net_splits", {})
    eq("GOODWILL 商家收入不变", net.get("merchant_net"), before)
    eq("GOODWILL 税款不变", net.get("tax_amount"), "8.90")
    eq("GOODWILL 骑手不变", net.get("rider_net"), "6.00")

    # E) 乱序：退款先于完单 -> 202 PENDING_ORDER，完单后自动回冲
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_OOO/refunds", {
        "event_id": "EVT_REF_OOO", "refund_id": "REF_OOO", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.00",
        "refunded_at": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z",
    })
    eq("乱序退款返回 202", st, 202)
    eq("乱序退款状态", r.get("status"), "PENDING_ORDER")
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_REF_OOO", store="S_REF"))
    st, _ = _req(base, "POST", "/api/v1/orders/ORD_REF_OOO/complete", {
        "event_id": "EVT_CMP_OOO", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, lst = _req(base, "GET", "/api/v1/orders/ORD_REF_OOO/refunds", headers={"X-Actor-Id": "HQ"})
    eq("乱序退款完单后自动回冲", lst.get("refund_count"), 1)

    # F) 超退拦截
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_REF_OVER", store="S_REF"))
    st, _ = _req(base, "POST", "/api/v1/orders/ORD_REF_OVER/complete", {
        "event_id": "EVT_CMP_OVER", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/ORD_REF_OVER/refunds", {
        "event_id": "EVT_REF_OVER", "refund_id": "REF_OVER", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "999.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "999.00",
        "refunded_at": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z",
    })
    check("超退被拦截(409/400)", st in (409, 400), f"{st} {r}")


def test_adjust_delivery(base):
    print("\n[组 R2-5] 骑手配送补贴调整（五方变动和为 0）")
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_ADJ"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_ADJ/complete", {
        "event_id": "EVT_CMP_ADJ", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, r = _req(base, "POST", "/api/v1/orders/ORD_ADJ/adjust-delivery", {
        "adjustment_id": "ADJ_R2_1", "extra_rider_payout": "4.00",
        "platform_share_ratio": "0.75", "agent_share_ratio": "0.25", "reason": "blizzard",
        "occurred_at": "2026-01-07T00:00:00Z", "recorded_at": "2026-01-07T00:00:02Z",
    })
    eq("配送补贴 200", st, 200)
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_ADJ/explain", headers={"X-Actor-Id": "HQ"})
    net = ex.get("net_splits", {})
    eq("骑手收入增加补贴", net.get("rider_net"), "10.00")
    # 平台承担 3.00，代理承担 1.00；顾客实付与商家货款不变
    eq("顾客实付不变", net.get("customer_paid"), "125.90")
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    print(f"    补贴后商家余额: {bal['settled_balance']}")


def test_disputes_and_charges(base):
    print("\n[组 R2-6] 争议冻结 / 仲裁罚没 / 增值扣费 / 穿仓追偿")
    st, _ = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_DISP"))
    st, r = _req(base, "POST", "/api/v1/orders/ORD_DISP/complete", {
        "event_id": "EVT_CMP_DISP", "rider_id": "R_STD",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, _ = _req(base, "POST", "/api/v1/settlements/release", {
        "release_id": "REL_R2_1", "country": "DE",
        "release_until": "2026-03-01T00:00:00Z", "recorded_at": "2026-03-01T00:00:00Z",
    })
    st, bal0 = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    st, r = _req(base, "POST", "/api/v1/disputes/open", {
        "dispute_id": "DISP_R2_1", "order_id": "ORD_DISP", "merchant_id": "M_DE",
        "freeze_amount": "40.00", "currency": "EUR", "reason": "foreign object",
        "opened_at": "2026-01-13T09:00:00Z", "recorded_at": "2026-01-13T09:00:02Z",
    })
    eq("争议立案 200", st, 200)
    eq("冻结金额", r.get("frozen_amount"), "40.00")
    st, bal1 = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    eq("冻结后可用余额减少", d(bal1["available_balance"]), d(bal0["available_balance"]) - Decimal("40.00"))

    st, r = _req(base, "POST", "/api/v1/disputes/DISP_R2_1/resolve", {
        "event_id": "EVT_RES_1", "verdict": "MERCHANT_PENALTY", "penalty_total": "30.00",
        "merchant_penalty_ratio": "1.00", "occurred_at": "2026-01-15T10:00:00Z",
        "recorded_at": "2026-01-15T10:00:02Z",
    })
    eq("仲裁结案 200", st, 200)
    eq("仲裁裁决", r.get("verdict"), "MERCHANT_PENALTY")
    st, bal2 = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    eq("罚没后全额解冻", bal2["frozen_balance"], "0.00")
    eq("仲裁后：全额解冻 + 罚没 30.00",
       d(bal2["available_balance"]), d(bal1["available_balance"]) + Decimal("40.00") - Decimal("30.00"))

    st, det = _req(base, "GET", "/api/v1/disputes/DISP_R2_1", headers={"X-Actor-Id": "HQ"})
    eq("争议详情状态", det.get("status"), "RESOLVED")
    eq("争议罚没金额", det.get("penalty_total"), "30.00")
    st, r = _req(base, "GET", "/api/v1/disputes/DISP_R2_1", headers={"X-Actor-Id": "AG_JP"})
    eq("跨分支查争议被拒 403", st, 403)

    # 增值服务费：商家 -(不含税+税)，平台 +不含税，税 +税
    st, r = _req(base, "POST", "/api/v1/value-added/charge", {
        "charge_id": "VAS_R2_1", "merchant_id": "M_DE", "country": "DE", "currency": "EUR",
        "service_type": "SAAS", "amount_ex_tax": "100.00", "tax_rate": "0.19",
        "occurred_at": "2026-01-18T00:00:00Z", "recorded_at": "2026-01-18T00:00:02Z",
    })
    eq("增值扣费 200", st, 200)
    eq("增值费含税总额", r.get("total_charged"), "119.00")

    # 穿仓欠款：把商家余额打穿后触发欠款，再主动追偿
    st, r = _req(base, "POST", "/api/v1/value-added/charge", {
        "charge_id": "VAS_R2_2", "merchant_id": "M_DE", "country": "DE", "currency": "EUR",
        "service_type": "AD", "amount_ex_tax": "100000.00", "tax_rate": "0.19",
        "occurred_at": "2026-01-18T00:00:00Z", "recorded_at": "2026-01-18T00:00:02Z",
    })
    eq("巨额增值扣费 200", st, 200)
    check("扣穿产生穿仓欠款", d(r.get("debt_incurred", "0")) > 0, str(r))
    st, bal3 = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    eq("欠款时可用余额为 0", bal3["available_balance"], "0.00")
    check("欠款池有余额", d(bal3["debt_balance"]) > 0, str(bal3))
    st, r = _req(base, "POST", "/api/v1/debt/clawback", {
        "clawback_id": "CLAW_R2_1", "merchant_id": "M_DE", "currency": "EUR",
        "recorded_at": "2026-01-22T00:00:00Z",
    })
    eq("主动追偿 200", st, 200)
    print(f"    追偿结果: {r}")


def test_brackets_and_reports(base):
    print("\n[组 R2-7] 月度阶梯清算与三视角审计报表")
    st, r = _req(base, "POST", "/api/v1/periods/settle-brackets", {
        "settlement_id": "BRK_R2_1", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z",
    })
    eq("月度阶梯清算 200", st, 200)
    check("清算返回调整列表", isinstance(r.get("adjustments"), list), str(r))
    for item in r.get("adjustments", []):
        total = d(item["delta_merchant_net"]) + d(item["delta_platform_net"]) + d(item["delta_agent_net"])
        eq("阶梯调整三方之和为 0", total, Decimal("0.00"))
    st, r2 = _req(base, "POST", "/api/v1/periods/settle-brackets", {
        "settlement_id": "BRK_R2_1", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z",
    })
    eq("阶梯清算幂等", r2.get("adjusted_merchants_count"), r.get("adjusted_merchants_count"))

    st, org = _req(base, "GET", "/api/v1/orgs/M_DE/ledger?period=2026-01", headers={"X-Actor-Id": "HQ"})
    eq("组织账本 200", st, 200)
    check("组织账本有条目", org.get("entry_count", 0) > 0, str(org))
    check("组织账本含币种合计", "EUR" in (org.get("totals_by_currency") or {}), str(org))
    st, org2 = _req(base, "GET", "/api/v1/orgs/M_DE/ledger?attribution_mode=CURRENT", headers={"X-Actor-Id": "HQ"})
    eq("当前归属模式 200", st, 200)
    eq("归属模式回显", org2.get("attribution_mode"), "CURRENT")

    st, stm = _req(base, "GET", "/api/v1/riders/R_GOLD/statement?currency=EUR", headers={"X-Actor-Id": "R_GOLD"})
    eq("骑手对账单 200", st, 200)
    check("骑手有收入", d(stm.get("total_earned", "0")) > 0, str(stm))
    st, r = _req(base, "GET", "/api/v1/riders/R_GOLD/statement", headers={"X-Actor-Id": "AG_JP"})
    eq("跨分支查骑手对账单被拒 403", st, 403)

    st, inv = _req(base, "GET", "/api/v1/merchants/M_DE/invoices/preview?period=2026-01&currency=EUR",
                   headers={"X-Actor-Id": "HQ"})
    eq("商家税票预览 200", st, 200)
    check("税票含分类税额", isinstance(inv.get("tax_by_category"), dict), str(inv))
    check("税票含增值费", "value_added_fees_ex_tax" in inv, str(inv))
    st, r = _req(base, "GET", "/api/v1/merchants/M_DE/invoices/preview?period=2026-01&currency=EUR",
                 headers={"X-Actor-Id": "S_DE"})
    eq("下级查商家税票被拒 403", st, 403)


def test_online_migration(base, db_file):
    print("\n[组 R2-8] 在线非破坏性 Schema 升级（第 1 轮老库平滑升级）")
    # 模拟"第 1 轮老库"：删除第 2 轮新增的表与列，仅保留第 1 轮的数据
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM orders")
    orders_before = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM ledger_entries")
    ledger_before = cur.fetchone()[0]
    for table in ("campaigns", "coupons", "contract_overrides", "refunds", "refund_states",
                  "disputes", "value_added_charges", "period_settlements", "release_batches"):
        cur.execute(f"DROP TABLE IF EXISTS {table}")
    for table, cols in (
        ("orders", ("gross_goods", "net_goods", "tax_total", "commission_platform", "commission_agent",
                    "platform_rate_used", "agent_rate_used", "delivery_paid", "rider_income",
                    "discount_total", "platform_subsidy", "agent_subsidy", "merchant_discount",
                    "campaign_id", "tax_base")),
        ("ledger_entries", ("commission_platform", "commission_agent", "delivery_paid", "rider_income",
                            "gross_goods", "frozen_delta", "campaign_id", "refund_id", "dispute_id",
                            "adjustment_id", "charge_id")),
    ):
        for col in cols:
            try:
                cur.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
            except sqlite3.OperationalError:
                pass
    conn.commit()
    conn.close()
    # 重启服务（模拟新版本上线）
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(_free_port()), "--db", str(db_file)],
        cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        time.sleep(1.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM orders")
    eq("升级后老订单全部保留", cur.fetchone()[0], orders_before)
    cur.execute("SELECT COUNT(*) FROM ledger_entries")
    eq("升级后老账本全部保留", cur.fetchone()[0], ledger_before)
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='campaigns'")
    check("第 2 轮新表已幂等重建", cur.fetchone() is not None)
    cur.execute("PRAGMA table_info(orders)")
    cols = {row[1] for row in cur.fetchall()}
    check("第 2 轮新列已增量补齐", "gross_goods" in cols and "tax_base" in cols, str(sorted(cols)))
    conn.close()


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r2_self_") as tmp:
        db_file = Path(tmp) / "r2.db"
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

            seed_r2(base)
            test_campaign_coupon(base)
            test_coupon_allocation(base)
            test_contract_override(base)
            test_refunds(base)
            test_adjust_delivery(base)
            test_disputes_and_charges(base)
            test_brackets_and_reports(base)
            test_online_migration(base, db_file)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    print("\n" + "=" * 60)
    if sc.FAILED:
        print(f"[FAIL] 共 {sc.PASSED} 项通过，{len(sc.FAILED)} 项失败：")
        for item in sc.FAILED:
            print("  -", item)
        return 1
    print(f"[PASS] 第 2 轮业务深度自测全部通过（{sc.PASSED} 项断言）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
