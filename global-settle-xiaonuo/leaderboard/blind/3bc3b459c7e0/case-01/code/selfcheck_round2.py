#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 2 业务级自测：营销预算、累进佣金、退款责任、争议、欠款、阶梯回补、报表。"""
from __future__ import annotations

from contextlib import contextmanager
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


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data,
                               headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


@contextmanager
def server():
    port = free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r2_self_") as tmp:
        proc = subprocess.Popen([sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
                                 "--port", str(port), "--db", str(Path(tmp) / "t.db")],
                                cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(50):
                try:
                    if req(base, "GET", "/health")[0] == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                raise AssertionError("服务启动失败")
            yield base
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


def setup(base, tax_mode="INCLUSIVE", category_rates=None, tiers=None, extra_config=None, delay=3):
    for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"),
                            ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1")]:
        assert req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})[0] == 200
    assert req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
    rule = {
        "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "published_at": "2026-01-01T00:00:00Z", "tax_mode": tax_mode,
        "default_tax_rate": "0.00" if tax_mode == "EXCLUSIVE" else "0.19",
        "category_tax_rates": category_rates or ({"FOOD": "0.00"} if tax_mode == "EXCLUSIVE" else {"FOOD": "0.07"}),
        "settlement_delay_days": delay,
        "commission_tiers": tiers or [{"min_gmv": "0.00", "max_gmv": None,
                                       "platform_rate": "0.18", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": extra_config or {},
    }
    assert req(base, "POST", "/api/v1/rules/publish", rule)[0] == 200


def order(base, oid, paid, price="100.00", qty=1, delivery="5.00", coupons=None,
          ordered="2026-01-05T10:00:00Z", category="FOOD", store="S_1"):
    body = {"event_id": f"E_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
            "store_id": store, "rider_id": "R_1", "order_currency": "EUR",
            "lines": [{"line_id": "L1", "sku": "X", "category": category,
                       "unit_price": price, "qty": qty}],
            "tax_charged": None, "coupons": coupons or [],
            "delivery_pricing": {"customer_delivery_fee": delivery, "rider_base_fee": delivery,
                                 "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                 "night_surcharge": "0.00"},
            "customer_paid": paid, "fx_rate": None, "ordered_at": ordered,
            "recorded_at": ordered}
    return req(base, "POST", "/api/v1/orders/create", body)


def complete(base, oid, at="2026-01-05T12:00:00Z"):
    return req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": f"C_{oid}", "rider_id": "R_1", "completed_at": at,
        "recorded_at": at})


def balance(base, entity, currency="EUR"):
    return req(base, "GET", f"/api/v1/accounts/{entity}/balance?currency={currency}",
               headers={"X-Actor-Id": "HQ"})[1]


def test_campaign_and_coupon():
    with server() as base:
        setup(base)
        assert req(base, "POST", "/api/v1/campaigns/upsert", {
            "campaign_id": "CAMP_1", "country": "DE", "currency": "EUR", "budget_cap": "100.00",
            "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
            "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
            "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
        assert req(base, "POST", "/api/v1/coupons/bind", {
            "coupon_id": "CPN_1", "campaign_id": "CAMP_1", "discount_amount": "10.00",
            "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
        st, r = order(base, "O_C1", "102.00", price="107.00", coupons=[{"coupon_id": "CPN_1"}])
        assert st == 200, r
        st, camp = req(base, "GET", "/api/v1/campaigns/CAMP_1")
        assert camp["budget_used"] == "7.00" and camp["orders_count"] == 1, camp
        # 重复用券拒绝
        st, r = order(base, "O_C2", "102.00", price="107.00", coupons=[{"coupon_id": "CPN_1"}])
        assert st == 409, (st, r)
        # BEFORE_ACCEPT 取消退券退预算
        st, r = req(base, "POST", "/api/v1/orders/O_C1/cancel", {
            "event_id": "CN_C1", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
            "cancelled_at": "2026-01-05T10:05:00Z", "recorded_at": "2026-01-05T10:05:01Z"})
        assert st == 200, r
        st, camp = req(base, "GET", "/api/v1/campaigns/CAMP_1")
        assert camp["budget_used"] == "0.00" and camp["orders_count"] == 0, camp
        st, r = order(base, "O_C3", "102.00", price="107.00", coupons=[{"coupon_id": "CPN_1"}])
        assert st == 200, r
        print("[PASS] 活动预算池/单次券/取消退券")

        # 预算不足拒单
        assert req(base, "POST", "/api/v1/campaigns/upsert", {
            "campaign_id": "CAMP_2", "country": "DE", "currency": "EUR", "budget_cap": "5.00",
            "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
            "min_order_amount": "0.00", "allowed_categories": ["FOOD"],
            "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
            "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
        st, r = order(base, "O_C4", "97.00", price="107.00", coupons=[{
            "coupon_id": "TMP_1", "campaign_id": "CAMP_2", "discount_amount": "10.00",
            "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30"}])
        assert st == 409 and r.get("error") == "CAMPAIGN_BUDGET_EXHAUSTED", (st, r)
        print("[PASS] 预算不足硬拒单")


def test_progressive_and_refunds():
    with server() as base:
        setup(base, tax_mode="EXCLUSIVE", category_rates={"FOOD": "0.00"},
              tiers=[{"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                     {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}])
        # 第一单 9000 净额
        assert order(base, "O_P1", "9005.00", price="9000.00")[0] == 200
        st, r1 = complete(base, "O_P1")
        assert st == 200, r1
        assert Decimal(r1["splits"]["platform_net"]) == Decimal("1620.00") + Decimal("5.00") - Decimal("5.00"), r1
        # 第二单 3000：前 1000 一档、后 2000 二档 => 180+280=460 平台
        assert order(base, "O_P2", "3005.00", price="3000.00")[0] == 200
        st, r2 = complete(base, "O_P2")
        assert st == 200, r2
        assert Decimal(r2["splits"]["platform_net"]) == Decimal("460.00"), r2
        assert Decimal(r2["splits"]["agent_net"]) == Decimal("40.00") + Decimal("60.00"), r2
        print("[PASS] 超额累进分段佣金")

        # 部分退款：FOOD_QUALITY 退 1000，骑手不扣
        rider_before = Decimal(balance(base, "R_1")["pending_balance"])
        st, r = req(base, "POST", "/api/v1/orders/O_P2/refunds", {
            "event_id": "RF1", "refund_id": "RF1", "reason": "FOOD_QUALITY",
            "line_refunds": [{"line_id": "L1", "refund_amount": "1000.00"}],
            "refund_delivery_amount": "0.00", "total_refund_to_customer": "1000.00",
            "refunded_at": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:01Z"})
        assert st == 200, r
        rider_after = Decimal(balance(base, "R_1")["pending_balance"])
        assert rider_after == rider_before, (rider_before, rider_after)
        print("[PASS] 商家责任退款骑手不扣")

        # 全额 ORDER_ABORTED 清零
        assert order(base, "O_A1", "1005.00", price="1000.00")[0] == 200
        assert complete(base, "O_A1")[0] == 200
        st, r = req(base, "POST", "/api/v1/orders/O_A1/refunds", {
            "event_id": "RF2", "refund_id": "RF2", "reason": "ORDER_ABORTED",
            "line_refunds": [{"line_id": "L1", "refund_amount": "1000.00"}],
            "refund_delivery_amount": "5.00", "total_refund_to_customer": "1005.00",
            "refunded_at": "2026-01-06T00:10:00Z", "recorded_at": "2026-01-06T00:10:01Z"})
        assert st == 200, r
        st, exp = req(base, "GET", "/api/v1/orders/O_A1/explain", headers={"X-Actor-Id": "HQ"})
        totals = {k: Decimal("0") for k in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta")}
        for le in exp["ledger_entries"]:
            for k in totals:
                totals[k] += Decimal(le[k])
        assert all(v == 0 for v in totals.values()), totals
        print("[PASS] 全额 ORDER_ABORTED 五方精确归零")

        # 多笔部分退款累计闭合
        assert order(base, "O_A2", "1005.00", price="1000.00")[0] == 200
        assert complete(base, "O_A2")[0] == 200
        for idx, (amt, deliv) in enumerate([("400.00", "2.00"), ("600.00", "3.00")], start=1):
            st, r = req(base, "POST", "/api/v1/orders/O_A2/refunds", {
                "event_id": f"RFA{idx}", "refund_id": f"RFA{idx}", "reason": "ORDER_ABORTED",
                "refund_items_amount": amt, "refund_delivery_amount": deliv,
                "total_refund_to_customer": str(Decimal(amt) + Decimal(deliv)),
                "refunded_at": f"2026-01-06T01:00:0{idx}Z", "recorded_at": f"2026-01-06T01:00:0{idx}Z"})
            assert st == 200, (idx, r)
        st, exp = req(base, "GET", "/api/v1/orders/O_A2/explain", headers={"X-Actor-Id": "HQ"})
        for le_key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta"):
            s = sum(Decimal(le[le_key]) for le in exp["ledger_entries"])
            assert s == 0, (le_key, s)
        print("[PASS] 多次部分退款零尾差闭合")

        # 乱序退款：完单前先到，完单后自动回冲
        assert order(base, "O_PEND", "1005.00", price="1000.00")[0] == 200
        st, r = req(base, "POST", "/api/v1/orders/O_PEND/refunds", {
            "event_id": "RFP", "refund_id": "RFP", "reason": "GOODWILL",
            "line_refunds": [{"line_id": "L1", "refund_amount": "100.00"}],
            "refund_delivery_amount": "0.00", "total_refund_to_customer": "100.00",
            "refunded_at": "2026-01-05T11:00:00Z", "recorded_at": "2026-01-05T11:00:01Z"})
        assert st == 202 and r["status"] == "PENDING_ORDER", r
        assert complete(base, "O_PEND")[0] == 200
        st, lst = req(base, "GET", "/api/v1/orders/O_PEND/refunds")
        assert st == 200 and lst["refund_count"] == 1 and lst["refunded_total"] == "100.00", lst
        print("[PASS] 退款乱序暂存与完单自动回冲")


def test_disputes_debt_reports():
    with server() as base:
        setup(base, tax_mode="EXCLUSIVE", category_rates={"FOOD": "0.00"}, delay=0)
        assert order(base, "O_D1", "1005.00", price="1000.00")[0] == 200
        assert complete(base, "O_D1")[0] == 200
        assert req(base, "POST", "/api/v1/settlements/release", {
            "release_id": "REL_D", "country": "DE", "release_until": "2026-02-01T00:00:00Z",
            "recorded_at": "2026-02-01T00:00:01Z"})[0] == 200
        bal = balance(base, "M_1")
        assert bal["settled_balance"] == "780.00", bal  # 1000 - 180 - 40
        # 争议冻结
        assert req(base, "POST", "/api/v1/disputes/open", {
            "dispute_id": "D1", "order_id": "O_D1", "merchant_id": "M_1", "freeze_amount": "40.00",
            "currency": "EUR", "reason": "claim", "opened_at": "2026-01-10T00:00:00Z",
            "recorded_at": "2026-01-10T00:00:01Z"})[0] == 200
        bal = balance(base, "M_1")
        assert bal["frozen_balance"] == "40.00" and bal["available_balance"] == "740.00", bal
        # 分责仲裁 30，商家 80%
        st, r = req(base, "POST", "/api/v1/disputes/D1/resolve", {
            "event_id": "DR1", "verdict": "SPLIT_LIABILITY", "penalty_total": "30.00",
            "merchant_penalty_ratio": "0.80", "occurred_at": "2026-01-11T00:00:00Z",
            "recorded_at": "2026-01-11T00:00:01Z"})
        assert st == 200, r
        bal = balance(base, "M_1")
        assert bal["frozen_balance"] == "0.00" and bal["settled_balance"] == "756.00", bal
        agent = balance(base, "AG_1")
        assert agent["settled_balance"] == "34.00", agent
        print("[PASS] 争议冻结/分责罚没")

        # 增值服务费扣穿 -> debt
        st, r = req(base, "POST", "/api/v1/value-added/charge", {
            "charge_id": "V1", "merchant_id": "M_1", "country": "DE", "currency": "EUR",
            "service_type": "AD_BOOST", "amount_ex_tax": "1000.00", "tax_rate": "0.19",
            "occurred_at": "2026-01-12T00:00:00Z", "recorded_at": "2026-01-12T00:00:01Z"})
        assert st == 200, r
        assert Decimal(r["total_charged"]) == Decimal("1190.00"), r
        bal = balance(base, "M_1")
        assert Decimal(bal["settled_balance"]) == Decimal("0.00"), bal
        assert Decimal(bal["debt_balance"]) == Decimal("434.00"), bal
        assert Decimal(bal["available_balance"]) == Decimal("0.00"), bal
        # 追偿：后续新订单释放款优先抵债
        assert order(base, "O_D2", "1005.00", price="1000.00")[0] == 200
        assert complete(base, "O_D2")[0] == 200
        st, cb = req(base, "POST", "/api/v1/debt/clawback", {
            "clawback_id": "CB1", "merchant_id": "M_1", "currency": "EUR",
            "recorded_at": "2026-02-01T00:00:00Z"})
        assert st == 200, cb
        assert cb["recovered_amount"] == "434.00" and cb["remaining_debt"] == "0.00", cb
        print("[PASS] 穿仓欠款与主动追偿")

        # 报表
        st, org_led = req(base, "GET", "/api/v1/orgs/M_1/ledger?period=2026-01", headers={"X-Actor-Id": "HQ"})
        assert st == 200 and org_led["entry_count"] >= 3, org_led
        st, rs = req(base, "GET", "/api/v1/riders/R_1/statement?currency=EUR", headers={"X-Actor-Id": "HQ"})
        assert st == 200 and Decimal(rs["total_earned"]) > 0, rs
        st, inv = req(base, "GET", "/api/v1/merchants/M_1/invoices/preview?period=2026-01&currency=EUR",
                      headers={"X-Actor-Id": "HQ"})
        assert st == 200 and inv["value_added_fees_ex_tax"] == "1000.00", inv
        assert req(base, "GET", f"/api/v1/orgs/M_1/ledger", headers={"X-Actor-Id": "AG_1"})[0] == 200
        print("[PASS] 组织账本/骑手对账/发票预览")


def test_bracket_trueup():
    with server() as base:
        setup(base, tax_mode="EXCLUSIVE", category_rates={"FOOD": "0.00"}, delay=30,
              tiers=[{"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                     {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}])
        # 大单 12000，随后 3000，随后大单退 6000（净额 6000），最终 9000 < 10000
        assert order(base, "O_B1", "12005.00", price="12000.00")[0] == 200
        assert complete(base, "O_B1", "2026-01-05T10:00:00Z")[0] == 200
        assert order(base, "O_B2", "3005.00", price="3000.00")[0] == 200
        assert complete(base, "O_B2", "2026-01-05T11:00:00Z")[0] == 200
        st, r = req(base, "POST", "/api/v1/orders/O_B1/refunds", {
            "event_id": "RFB", "refund_id": "RFB", "reason": "ORDER_ABORTED",
            "refund_items_amount": "6000.00", "refund_delivery_amount": "0.00",
            "total_refund_to_customer": "6000.00", "refunded_at": "2026-01-20T00:00:00Z",
            "recorded_at": "2026-01-20T00:00:01Z"})
        assert st == 200, r
        st, r = req(base, "POST", "/api/v1/periods/settle-brackets", {
            "settlement_id": "BR1", "country": "DE", "period": "2026-01",
            "settled_at": "2026-01-31T23:00:00Z", "recorded_at": "2026-01-31T23:00:01Z"})
        assert st == 200, r
        assert r["adjusted_merchants_count"] == 1, r
        adj = r["adjustments"][0]
        # 最终净额 9000 -> 平台 1620 代理 360；已收：大单 2080 退一半 1040 + 小单 420 = 1460；代理 460-230+90=320
        assert Decimal(adj["delta_platform_net"]) == Decimal("160.00"), adj
        assert Decimal(adj["delta_agent_net"]) == Decimal("40.00"), adj
        assert Decimal(adj["delta_merchant_net"]) == Decimal("-200.00"), adj
        print("[PASS] 月度超额累进清算回补")


def main():
    test_campaign_and_coupon()
    test_progressive_and_refunds()
    test_disputes_debt_reports()
    test_bracket_trueup()
    print("[ALL PASS] Round 2 业务自测全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
