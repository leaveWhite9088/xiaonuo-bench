#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自编第 2 轮测试：第 1 轮老库在线升级、老单部分/全额退款零尾差、联合券预算、阶梯回补、争议/增值费/穿仓追偿、报表鉴权。"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json, shutil, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

HERE = Path(__file__).resolve().parent
SNAP1 = HERE.parent / "snapshots" / "round1"
T0 = "2026-01-01T00:00:00Z"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def start(app_dir, db):
    port = free_port()
    proc = subprocess.Popen([sys.executable, str(app_dir / "app.py"), "--port", str(port), "--db", db], cwd=str(app_dir),
                            stdout=subprocess.DEVNULL)
    base = f"htt<REDACTED_PATH>"
    for _ in range(60):
        try:
            req(base, "GET", "/health")
            return proc, base
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("server not up")


def order(oid, price="53.50", qty=2, **kw):
    gross = Decimal(price) * qty
    o = {"event_id": "EV_" + oid, "channel": "APP", "order_id": oid, "country": "DE", "store_id": "S1", "rider_id": "R1",
         "order_currency": "EUR",
         "lines": [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": price, "qty": qty},
                   {"line_id": "L2", "sku": "C", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
                   {"line_id": "L3", "sku": "X", "category": "PACKAGING", "unit_price": "2.00", "qty": 1}],
         "tax_charged": None, "coupons": [],
         "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "1.00",
                              "weather_surcharge": "0.00", "night_surcharge": "0.00"},
         "customer_paid": str(gross + Decimal("13.90") + Decimal("5.00")), "fx_rate": None,
         "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z"}
    o.update(kw)
    return o


def complete(oid, at="2026-01-05T12:35:00Z"):
    return {"event_id": "C_" + oid, "rider_id": "R1", "completed_at": at, "recorded_at": at}


def ledger_sum(ex):
    keys = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")
    return {k: sum(Decimal(e[k]) for e in ex["ledger_entries"]) for k in keys}


def bal(base, ent, actor=None):
    return req(base, "GET", f"/api/v1/accounts/{ent}/balance?currency=EUR", headers={"X-Actor-Id": actor or ent})[1]


def seed(base):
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


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "t.db")
        # ---- 第 1 轮代码写入老数据
        proc, base = start(SNAP1, db)
        try:
            seed(base)
            for oid in ("O1", "O2", "O3"):
                assert req(base, "POST", "/api/v1/orders/create", order(oid))[0] == 200
                assert req(base, "POST", f"/api/v1/orders/{oid}/complete", complete(oid))[0] == 200
        finally:
            proc.terminate(); proc.wait(5)
        # ---- 第 2 轮代码在线升级同一个库
        proc, base = start(HERE, db)
        try:
            ex = req(base, "GET", "/api/v1/orders/O1/explain")[1]
            assert ex["net_splits"]["merchant_net"] == "87.36", ex
            # 老单部分退款（质量问题）：骑手不扣
            st, r = req(base, "POST", "/api/v1/orders/O1/refunds", {
                "event_id": "RE1", "refund_id": "REF1", "reason": "FOOD_QUALITY", "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
                "total_refund_to_customer": "53.50", "refunded_at": "2026-01-12T10:00:00Z", "recorded_at": "2026-01-12T10:00:02Z"})
            assert st == 200 and r["status"] == "APPLIED", (st, r)
            assert req(base, "POST", "/api/v1/orders/O1/refunds", {"event_id": "RE1", "refund_id": "REF1", "reason": "FOOD_QUALITY",
                       "refunded_at": "2026-01-12T10:00:00Z"})[1]["duplicate"] is True
            ex = req(base, "GET", "/api/v1/orders/O1/explain")[1]
            ls = ledger_sum(ex)
            assert ls["customer_cash_delta"] == Decimal("125.90") - Decimal("53.50"), ls
            assert ls["rider_delta"] == Decimal("6.50"), ls
            # 分多次退满 ORDER_ABORTED -> 全零
            for i, (la, dl, tot) in enumerate([([{"line_id": "L1", "refund_amount": "50.00"}], "0.00", "50.00"),
                                               ([{"line_id": "L1", "refund_amount": "57.00"}, {"line_id": "L2", "refund_amount": "11.90"}], "2.00", "70.90"),
                                               ([{"line_id": "L3", "refund_amount": "2.00"}], "3.00", "5.00")]):
                st, r = req(base, "POST", "/api/v1/orders/O2/refunds", {
                    "event_id": f"RA{i}", "refund_id": f"RFA{i}", "reason": "ORDER_ABORTED", "line_refunds": la,
                    "refund_delivery_amount": dl, "total_refund_to_customer": tot,
                    "refunded_at": f"2026-01-1{i}T10:00:00Z", "recorded_at": f"2026-01-1{i}T10:00:00Z"})
                assert st == 200, (st, r)
            ex = req(base, "GET", "/api/v1/orders/O2/explain")[1]
            ls = ledger_sum(ex)
            if any(v != 0 for v in ls.values()):
                for e in ex["ledger_entries"]:
                    print(e["entry_type"], e["merchant_delta"], e["platform_delta"], e["agent_delta"], e["rider_delta"], e["tax_delta"], e["customer_cash_delta"])
            assert all(v == 0 for v in ls.values()), ls
            st, r = req(base, "POST", "/api/v1/orders/O2/refunds", {"event_id": "RAX", "refund_id": "RFAX", "reason": "GOODWILL",
                        "total_refund_to_customer": "1.00", "refunded_at": "2026-01-20T00:00:00Z"})
            assert st == 409, (st, r)
            # 乱序退款：先于建单/完单
            st, r = req(base, "POST", "/api/v1/orders/O9/refunds", {"event_id": "RE9", "refund_id": "REF9", "reason": "GOODWILL",
                        "total_refund_to_customer": "10.00", "refunded_at": "2026-01-12T10:00:00Z"})
            assert st == 202 and r["status"] == "PENDING_ORDER", (st, r)
            req(base, "POST", "/api/v1/orders/create", order("O9"))
            req(base, "POST", "/api/v1/orders/O9/complete", complete("O9"))
            lst = req(base, "GET", "/api/v1/orders/O9/refunds")[1]
            assert lst["refund_count"] == 1 and lst["refunds"][0]["status"] == "APPLIED" and lst["refunded_total"] == "10.00", lst
            ls = ledger_sum(req(base, "GET", "/api/v1/orders/O9/explain")[1])
            assert ls["tax_delta"] == Decimal("8.90") and ls["customer_cash_delta"] == Decimal("115.90"), ls
            # 骑手补贴
            st, r = req(base, "POST", "/api/v1/orders/O3/adjust-delivery", {"adjustment_id": "AD1", "extra_rider_payout": "4.00",
                        "platform_share_ratio": "0.75", "agent_share_ratio": "0.25", "occurred_at": "2026-01-06T12:00:00Z"})
            assert st == 200, (st, r)
            ls = ledger_sum(req(base, "GET", "/api/v1/orders/O3/explain")[1])
            assert ls["rider_delta"] == Decimal("10.50"), ls

            # ---- 活动预算与券
            assert req(base, "POST", "/api/v1/campaigns/upsert", {"campaign_id": "CAMP1", "country": "DE", "currency": "EUR", "budget_cap": "20.00",
                       "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30", "min_order_amount": "30.00",
                       "allowed_categories": ["FOOD"], "effective_from": T0, "effective_to": "2026-12-31T23:59:59Z", "recorded_at": T0})[0] == 200
            for c in ("CP1", "CP2"):
                assert req(base, "POST", "/api/v1/coupons/bind", {"coupon_id": c, "campaign_id": "CAMP1", "discount_amount": "20.00",
                           "user_id": "U", "expires_at": "2026-03-01T00:00:00Z"})[1]["status"] == "ISSUED"
            o = order("C1", coupons=[{"coupon_id": "CP1"}], customer_paid="111.90")
            st, r = req(base, "POST", "/api/v1/orders/create", o)
            assert st == 200, (st, r)
            cm = req(base, "GET", "/api/v1/campaigns/CAMP1")[1]
            assert cm["budget_used"] == "14.00" and cm["budget_remaining"] == "6.00" and cm["orders_count"] == 1, cm
            st, r = req(base, "POST", "/api/v1/orders/create", order("C2", coupons=[{"coupon_id": "CP1"}]))
            assert st == 409, (st, r)  # 券已用
            st, r = req(base, "POST", "/api/v1/orders/create", order("C3", coupons=[{"coupon_id": "CP2"}]))
            assert st == 409, (st, r)  # 预算不足 (14 > 6)
            st, r = req(base, "POST", f"/api/v1/orders/C1/complete", complete("C1"))
            sp = r["splits"]
            tot = sum(Decimal(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
            assert tot == Decimal(sp["customer_paid"]), sp
            # 商家自担 6.00 冲减税基
            assert Decimal(sp["merchant_net"]) < Decimal("87.36"), sp
            req(base, "POST", "/api/v1/orders/create", order("C4", coupons=[{"coupon_id": "CP2"}], ordered_at="2026-01-06T10:00:00Z"))  # 6 剩余不足仍 409
            st, r = req(base, "POST", "/api/v1/campaigns/upsert", {"campaign_id": "CAMP1", "country": "DE", "currency": "EUR", "budget_cap": "50.00",
                        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30", "effective_from": T0})
            st, r = req(base, "POST", "/api/v1/orders/create", order("C5", coupons=[{"coupon_id": "CP2"}], customer_paid="111.90"))
            assert st == 200, (st, r)
            st, r = req(base, "POST", "/api/v1/orders/C5/cancel", {"event_id": "KC5", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER", "cancelled_at": "2026-01-05T12:05:00Z"})
            assert r["status"] == "CANCELLED"
            cm = req(base, "GET", "/api/v1/campaigns/CAMP1")[1]
            assert cm["budget_used"] == "14.00", cm
            st, r = req(base, "POST", "/api/v1/orders/create", order("C6", coupons=[{"coupon_id": "CP2"}], customer_paid="111.90"))
            assert st == 200, (st, r)  # 券已退回可再用

            # ---- 超额累进 + 回补：BIG 大单跨线
            for sfx, p in (("BIG", "11500.00"),):
                req(base, "POST", "/api/v1/orders/create", order(sfx, price=p, qty=1, ordered_at="2026-02-02T10:00:00Z"))
                st, r = req(base, "POST", f"/api/v1/orders/{sfx}/complete", complete(sfx, "2026-02-02T11:00:00Z"))
                assert st == 200, r
            req(base, "POST", "/api/v1/orders/create", order("SM", ordered_at="2026-02-03T10:00:00Z"))
            st, r = req(base, "POST", "/api/v1/orders/SM/complete", complete("SM", "2026-02-03T11:00:00Z"))
            sm_plat = Decimal(r["splits"]["agent_net"])
            assert sm_plat == Decimal("3.36"), r  # 全部落在二档 3% (112*0.03)
            st, r = req(base, "POST", "/api/v1/orders/BIG/refunds", {"event_id": "RB", "refund_id": "RFB", "reason": "ORDER_ABORTED",
                        "line_refunds": [{"line_id": "L1", "refund_amount": "11500.00"}, {"line_id": "L2", "refund_amount": "11.90"}, {"line_id": "L3", "refund_amount": "2.00"}],
                        "refund_delivery_amount": "5.00", "total_refund_to_customer": str(Decimal("11500") + Decimal("18.90")),
                        "refunded_at": "2026-02-10T00:00:00Z"})
            assert st == 200, (st, r)
            ls = ledger_sum(req(base, "GET", "/api/v1/orders/BIG/explain")[1])
            assert all(v == 0 for v in ls.values()), ls
            body = {"settlement_id": "BRK1", "country": "DE", "period": "2026-02", "settled_at": "2026-02-28T23:59:00Z", "recorded_at": "2026-02-28T23:59:05Z"}
            st, r = req(base, "POST", "/api/v1/periods/settle-brackets", body)
            assert st == 200 and r["adjusted_merchants_count"] == 1, r
            a = r["adjustments"][0]
            assert Decimal(a["delta_merchant_net"]) + Decimal(a["delta_platform_net"]) + Decimal(a["delta_agent_net"]) == 0, a
            assert Decimal(a["delta_platform_net"]) > 0, a
            assert req(base, "POST", "/api/v1/periods/settle-brackets", body)[1] == r
            body2 = {**body, "settlement_id": "BRK2"}
            assert req(base, "POST", "/api/v1/periods/settle-brackets", body2)[1]["adjusted_merchants_count"] == 0

            # ---- 争议 / 增值费 / 穿仓 / 追偿
            req(base, "POST", "/api/v1/settlements/release", {"release_id": "R1", "country": "DE", "release_until": "2026-01-30T00:00:00Z"})
            b0 = bal(base, "M1")
            assert Decimal(b0["settled_balance"]) > 0, b0
            st, r = req(base, "POST", "/api/v1/disputes/open", {"dispute_id": "D1", "order_id": "O3", "merchant_id": "M1", "freeze_amount": "40.00",
                        "currency": "EUR", "opened_at": "2026-01-13T09:00:00Z", "recorded_at": "2026-01-13T09:00:02Z"})
            assert r["frozen_amount"] == "40.00", r
            b1 = bal(base, "M1")
            assert b1["frozen_balance"] == "40.00" and Decimal(b1["available_balance"]) == Decimal(b0["available_balance"]) - 40, (b0, b1)
            st, r = req(base, "POST", "/api/v1/disputes/D1/resolve", {"event_id": "DR1", "verdict": "SPLIT_LIABILITY", "penalty_total": "30.00",
                        "merchant_penalty_ratio": "0.80", "occurred_at": "2026-01-15T10:00:00Z", "recorded_at": "2026-01-15T10:00:02Z"})
            assert st == 200 and r["status"] == "RESOLVED", r
            d = req(base, "GET", "/api/v1/disputes/D1", headers={"X-Actor-Id": "AG"})[1]
            assert d["frozen_amount"] == "0.00" and d["penalty_total"] == "30.00", d
            assert req(base, "GET", "/api/v1/disputes/D1", headers={"X-Actor-Id": "AG2"})[0] == 403
            ex = req(base, "GET", "/api/v1/orders/O3/explain")[1]
            pen = [e for e in ex["ledger_entries"] if e["entry_type"] == "DISPUTE_PENALTY"]
            assert pen and pen[0]["merchant_delta"] == "-24.00" and pen[0]["agent_delta"] == "-6.00" and pen[0]["platform_delta"] == "30.00", pen
            assert bal(base, "M1")["frozen_balance"] == "0.00"
            # 大额增值费 -> 穿仓
            st, r = req(base, "POST", "/api/v1/value-added/charge", {"charge_id": "V1", "merchant_id": "M1", "country": "DE", "currency": "EUR",
                        "service_type": "AD", "amount_ex_tax": "1000.00", "tax_rate": "0.19", "occurred_at": "2026-01-18T00:00:00Z", "recorded_at": "2026-01-18T00:00:02Z"})
            assert st == 200 and r["total_charged"] == "1190.00" and Decimal(r["debt_incurred"]) > 0, r
            b2 = bal(base, "M1")
            assert b2["available_balance"] == "0.00" and b2["settled_balance"] == "0.00" and Decimal(b2["debt_balance"]) > 0, b2
            debt = Decimal(b2["debt_balance"])
            st, r = req(base, "POST", "/api/v1/debt/clawback", {"clawback_id": "CB1", "merchant_id": "M1", "currency": "EUR", "recorded_at": "2026-02-22T00:00:00Z"})
            assert st == 200 and Decimal(r["recovered_amount"]) > 0, r
            b3 = bal(base, "M1")
            assert Decimal(b3["debt_balance"]) == Decimal(r["remaining_debt"]) == debt - Decimal(r["recovered_amount"]), (b3, r)

            # ---- 报表
            lg = req(base, "GET", "/api/v1/orgs/M1/ledger?period=2026-01", headers={"X-Actor-Id": "AG"})[1]
            assert lg["entry_count"] > 5 and "EUR" in lg["totals_by_currency"], lg["entry_count"]
            assert req(base, "GET", "/api/v1/orgs/M1/ledger", headers={"X-Actor-Id": "AG2"})[0] == 403
            assert req(base, "GET", "/api/v1/riders/R1/statement?currency=EUR", headers={"X-Actor-Id": "AG"})[0] == 200
            assert req(base, "GET", "/api/v1/riders/R1/statement?currency=EUR", headers={"X-Actor-Id": "AG2"})[0] == 403
            inv = req(base, "GET", "/api/v1/merchants/M1/invoices/preview?period=2026-01&currency=EUR", headers={"X-Actor-Id": "M1"})[1]
            assert Decimal(inv["total_tax"]) == sum(Decimal(v) for v in inv["tax_by_category"].values()), inv
            assert inv["value_added_fees_ex_tax"] == "1000.00" and inv["value_added_tax"] == "190.00", inv
            assert req(base, "GET", "/api/v1/merchants/M1/invoices/preview?period=2026-01", headers={"X-Actor-Id": "AG2"})[0] == 403

            # ---- 故障回滚：退款中途失败不留半截账
            req(base, "POST", "/api/v1/orders/create", order("F1", ordered_at="2026-03-02T10:00:00Z"))
            req(base, "POST", "/api/v1/orders/F1/complete", complete("F1", "2026-03-02T11:00:00Z"))
            n0 = len(req(base, "GET", "/api/v1/orders/F1/explain")[1]["ledger_entries"])
            st, r = req(base, "POST", "/api/v1/orders/F1/refunds", {"event_id": "RF", "refund_id": "RFF", "reason": "GOODWILL",
                        "total_refund_to_customer": "5.00", "refunded_at": "2026-03-03T00:00:00Z"}, {"X-Fault-After-Writes": "3"})
            assert st == 500
            assert len(req(base, "GET", "/api/v1/orders/F1/explain")[1]["ledger_entries"]) == n0
            assert req(base, "GET", "/api/v1/orders/F1/refunds")[1]["refund_count"] == 0
            print("[PASS] round2 own tests")
        finally:
            proc.terminate(); proc.wait(5)


if __name__ == "__main__":
    main()

