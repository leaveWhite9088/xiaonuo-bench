#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手自编边界自测（Round 2）：预算池硬上限、单次券、券税基、协议覆盖、累进分段、
多次退款零尾差、责任归属、争议仲裁总账闭环、穿仓追偿与月度阶梯回补。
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
        with urllib.request.urlopen(r, timeout=6.0) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def five_party(sp: dict) -> Decimal:
    return sum(Decimal(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))


ORG = [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"), ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1"),
       ("AG_2", "AGENT", "HQ"), ("M_2", "MERCHANT", "AG_2"), ("S_2", "STORE", "M_2")]
RULE = {"rule_id": "R_DE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "PACKAGING": "0.00"},
        "settlement_delay_days": 2,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "1000.00", "platform_rate": "0.20", "agent_rate": "0.05"},
            {"min_gmv": "1000.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
        "annual_rebate_tiers": [], "ext_config": {}}
CART2 = [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": "53.50", "qty": 2},
         {"line_id": "L2", "sku": "P", "category": "PACKAGING", "unit_price": "1.00", "qty": 2}]


def order(oid, store, rider, lines, paid, coupons=None, at="2026-01-05T10:00:00Z", delivery=None):
    return {"event_id": f"EO_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
            "store_id": store, "rider_id": rider, "order_currency": "EUR", "lines": lines,
            "tax_charged": None, "coupons": coupons or [],
            "delivery_pricing": delivery or {"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                                             "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                             "night_surcharge": "0.00"},
            "customer_paid": paid, "fx_rate": None, "ordered_at": at,
            "recorded_at": at.replace("00Z", "01Z")}


def complete(base, oid, rider="R_1", at="2026-01-05T11:00:00Z"):
    return _req(base, "POST", f"/api/v1/orders/{oid}/complete",
                {"event_id": f"EC_{oid}", "rider_id": rider, "completed_at": at,
                 "recorded_at": at.replace("00Z", "01Z")})


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r2_self_") as tmp:
        db_file = Path(tmp) / "self2.db"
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
                _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
                    "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "STANDARD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            st, _ = _req(base, "POST", "/api/v1/rules/publish", RULE)
            ok(st == 200, "rule publish")

            # ---- 1. 活动池 + 单次券 + 预算硬上限 ----
            st, _ = _req(base, "POST", "/api/v1/campaigns/upsert", {
                "campaign_id": "CAMP_A", "country": "DE", "currency": "EUR", "budget_cap": "8.00",
                "platform_ratio": "0.50", "agent_ratio": "0.25", "merchant_ratio": "0.25",
                "min_order_amount": "10.00", "allowed_categories": ["FOOD"],
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "recorded_at": "2026-01-01T00:00:00Z"})
            ok(st == 200, "campaign upsert")
            st, _ = _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CP_A", "campaign_id": "CAMP_A", "discount_amount": "10.00",
                "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            ok(st == 200, "coupon bind")
            # 补贴 = 平台5.00 + 代理2.50 = 7.50 <= 8.00 可过
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_C1", "S_1", "R_1", CART2, "102.00", coupons=[{"coupon_id": "CP_A"}]))
            ok(st == 200, "预算内用券下单", str(r))
            st, c = _req(base, "GET", "/api/v1/campaigns/CAMP_A")
            ok(c.get("budget_used") == "7.50" and c.get("budget_remaining") == "0.50"
               and c.get("orders_count") == 1, "budget_used=7.50", str(c))
            # 已用券不可重用
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_C2", "S_1", "R_1", CART2, "102.00", coupons=[{"coupon_id": "CP_A"}]))
            ok(st == 409, "重复用券 -> 409", str((st, r)))
            # 预算只剩 0.50，再发一张券必拒
            _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CP_B", "campaign_id": "CAMP_A", "discount_amount": "4.00",
                "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_C3", "S_1", "R_1", CART2, "102.00", coupons=[{"coupon_id": "CP_B"}]))
            ok(st == 409 and r.get("error") == "INSUFFICIENT_BUDGET", "预算不足拒单 409", str((st, r)))
            # BEFORE_ACCEPT 全额无责取消：券退回 + 预算全额回退
            st, r = _req(base, "POST", "/api/v1/orders/O_C1/cancel", {
                "event_id": "EV_CAN_C1", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T10:05:00Z", "recorded_at": "2026-01-05T10:05:01Z"})
            ok(st == 200, "BEFORE_ACCEPT 取消")
            st, c = _req(base, "GET", "/api/v1/campaigns/CAMP_A")
            ok(c.get("budget_used") == "0.00", "取消后预算全额回退", str(c))
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_C1B", "S_1", "R_1", CART2, "102.00", coupons=[{"coupon_id": "CP_A"}]))
            ok(st == 200, "取消后券恢复可用", str((st, r)))

            # ---- 2. 券税基与补贴结算数字 ----
            st, r = complete(base, "O_C1B")
            sp = r.get("splits", {})
            # 商品 107+2=109，券 10 仅 FOOD 行：商家自担 2.50 -> FOOD 有效 104.50
            # tax = 104.50*0.07/1.07 = 6.8364...->6.84 + PACK 0 = 6.84；net=102.16
            # 累进 0..102.16 全一档 20%/5% -> 20.43 / 5.11；补贴 plat 5.00 agent 2.50
            # rider 4.00, fee 4.00 -> platform = 20.43+0-5.00=15.43; agent=5.11-2.50=2.61
            # merchant = 102 - (15.43+2.61+4.00+6.84) = 73.12
            ok(sp.get("tax_amount") == "6.84", "券后税基剥离", str(sp))
            ok(sp.get("platform_net") == "14.93" and sp.get("agent_net") == "2.48"
               and sp.get("merchant_net") == "73.75", "补贴冲减平台/代理、商家补齐", str(sp))
            ok(five_party(sp) == Decimal("102.00"), "券单五方守恒")

            # ---- 3. 协议覆盖优先级 ----
            _req(base, "POST", "/api/v1/contracts/override", {
                "contract_id": "CTR_M", "target_id": "M_1", "target_type": "MERCHANT",
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                                      "platform_rate": "0.15", "agent_rate": "0.01"}],
                "settlement_delay_days": 5, "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"})
            _req(base, "POST", "/api/v1/contracts/override", {
                "contract_id": "CTR_S", "target_id": "S_1", "target_type": "STORE",
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                                      "platform_rate": "0.08", "agent_rate": "0.02"}],
                "settlement_delay_days": 1, "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_CTR", "S_1", "R_1", CART2, "113.00"))
            st, r = complete(base, "O_CTR")
            sp = r.get("splits", {})
            # 无券：tax=107*0.07/1.07=7.00 net=106.00；门店协议 8%/2% -> 8.48/2.12
            ok(sp.get("agent_net") == "2.04" and sp.get("platform_net") == "8.16",
               "门店协议 > 商家协议", str(sp))
            st, exp = _req(base, "GET", "/api/v1/orders/O_CTR/explain", headers={"X-Actor-Id": "HQ"})
            # 门店担保期 1 天
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_R2A", "country": "DE",
                "release_until": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:01Z"})
            st, exp = _req(base, "GET", "/api/v1/orders/O_CTR/explain", headers={"X-Actor-Id": "HQ"})
            ok(exp.get("funds_stage") == "RELEASED", "门店协议 delay=1 提前释放", str(exp.get("funds_stage")))
            # M_2 无协议走国家规则
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_ND", "S_2", "R_1", CART2, "113.00"))
            st, r = complete(base, "O_ND")
            ok(r["splits"]["agent_net"] == "5.10", "无协议走国家规则 5%", str(r.get("splits")))

            # ---- 4. 累进分段（9000+3000 场景 mini 版） ----
            big = [{"line_id": "L1", "sku": "X", "category": "PACKAGING", "unit_price": "1000.00", "qty": 1}]
            for i in range(2):
                oid = f"O_PR{i}"
                _req(base, "POST", "/api/v1/orders/create",
                     order(oid, "S_2", "R_1", big, "1004.00",
                           at=f"2026-02-0{i+1}T10:00:00Z",
                           delivery={"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                                     "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                     "night_surcharge": "0.00"}))
            st, r = complete(base, "O_PR0", at="2026-02-01T11:00:00Z")
            sp0 = r["splits"]
            ok(sp0["platform_net"] == "200.00" and sp0["agent_net"] == "50.00", "PR0 全落一档", str(sp0))
            st, r = complete(base, "O_PR1", at="2026-02-02T11:00:00Z")
            sp1 = r["splits"]
            # 1000 - 0/1000 边界: [0,1000) 0 元? prior=1000 -> amount 1000 全落二档 10%/2%
            ok(sp1["platform_net"] == "100.00" and sp1["agent_net"] == "20.00",
               "PR1 越线全落二档", str(sp1))

            # ---- 5. 多次部分退款 + 零尾差 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_ND/refunds", {
                "event_id": "ER_A", "refund_id": "RF_A", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "50.00"}],
                "refund_delivery_amount": "1.00", "total_refund_to_customer": "51.00",
                "refunded_at": "2026-02-03T10:00:00Z", "recorded_at": "2026-02-03T10:00:01Z"})
            ok(st == 200 and r.get("status") == "APPLIED", "部分退款#1", str(r))
            st, r = _req(base, "POST", "/api/v1/orders/O_ND/refunds", {
                "event_id": "ER_B", "refund_id": "RF_B", "reason": "ORDER_ABORTED",
                "refund_items_amount": "59.00", "refund_delivery_amount": "3.00",
                "total_refund_to_customer": "62.00",
                "refunded_at": "2026-02-04T10:00:00Z", "recorded_at": "2026-02-04T10:00:01Z"})
            ok(st == 200 and r.get("status") == "APPLIED", "剩余比例退满 100%", str(r))
            st, exp = _req(base, "GET", "/api/v1/orders/O_ND/explain", headers={"X-Actor-Id": "HQ"})
            net = exp["net_splits"]
            ok(all(Decimal(net[k]) == 0 for k in
                   ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")),
               "退满 100% 五方精确归零", str(net))
            st, lst = _req(base, "GET", "/api/v1/orders/O_ND/refunds", headers={"X-Actor-Id": "AG_2"})
            ok(lst.get("refund_count") == 2 and Decimal(lst.get("refunded_total", "0")) == Decimal("113.00"),
               "退款列表与累计", str(lst))
            st, r = _req(base, "POST", "/api/v1/orders/O_ND/refunds", {
                "event_id": "ER_C", "refund_id": "RF_C", "reason": "GOODWILL",
                "refund_items_amount": "1.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "1.00",
                "refunded_at": "2026-02-05T10:00:00Z", "recorded_at": "2026-02-05T10:00:01Z"})
            ok(st in (400, 409), "超退拒绝", str((st, r)))

            # ---- 6. FOOD_QUALITY：骑手不扣 + 商家背配送窟窿 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_CTR/refunds", {
                "event_id": "ER_D", "refund_id": "RF_D", "reason": "FOOD_QUALITY",
                "refund_items_amount": "50.00", "refund_delivery_amount": "4.00",
                "total_refund_to_customer": "54.00",
                "refunded_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:01Z"})
            ok(st == 200, "餐损退款", str(r))
            st, exp = _req(base, "GET", "/api/v1/orders/O_CTR/explain", headers={"X-Actor-Id": "HQ"})
            entries = {e["entry_type"]: e for e in exp["ledger_entries"]}
            ok("REFUND" in entries and Decimal(entries["REFUND"]["rider_delta"]) == 0
               and Decimal(entries["REFUND"]["merchant_delta"]) == Decimal("-46.11"),
               "餐损骑手零扣、商家背配送", str(entries.get("REFUND")))
            ok(sum(Decimal(entries["REFUND"][k]) for k in
                   ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta"))
               == Decimal(entries["REFUND"]["customer_cash_delta"]), "退款分录五方守恒")

            # ---- 7. GOODWILL：平台全额关怀 ----
            _req(base, "POST", "/api/v1/orders/create", order("O_GW", "S_2", "R_1", CART2, "113.00",
                                                              at="2026-03-01T10:00:00Z"))
            complete(base, "O_GW", at="2026-03-01T11:00:00Z")
            st, r = _req(base, "POST", "/api/v1/orders/O_GW/refunds", {
                "event_id": "ER_GW", "refund_id": "RF_GW", "reason": "GOODWILL",
                "refund_items_amount": "5.00", "refund_delivery_amount": "2.00",
                "total_refund_to_customer": "7.00",
                "refunded_at": "2026-03-02T10:00:00Z", "recorded_at": "2026-03-02T10:00:01Z"})
            ok(st == 200, "关怀退款", str(r))
            st, exp = _req(base, "GET", "/api/v1/orders/O_GW/explain", headers={"X-Actor-Id": "HQ"})
            ref = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            ok(Decimal(ref["platform_delta"]) == Decimal("-7.00")
               and Decimal(ref["merchant_delta"]) == 0 and Decimal(ref["tax_delta"]) == 0,
               "GOODWILL 平台全额承担", str(ref))

            # ---- 8. adjust-delivery 五方和为 0 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_GW/adjust-delivery", {
                "adjustment_id": "ADJ_GW", "extra_rider_payout": "4.00",
                "platform_share_ratio": "0.75", "agent_share_ratio": "0.25",
                "reason": "blizzard", "occurred_at": "2026-03-03T10:00:00Z",
                "recorded_at": "2026-03-03T10:00:01Z"})
            ok(st == 200, "追加补贴", str(r))
            st, exp = _req(base, "GET", "/api/v1/orders/O_GW/explain", headers={"X-Actor-Id": "HQ"})
            adj = [e for e in exp["ledger_entries"] if e["entry_type"] == "DELIVERY_ADJUSTMENT"][0]
            ok(Decimal(adj["rider_delta"]) == 4 and Decimal(adj["platform_delta"]) == Decimal("-3.00")
               and Decimal(adj["agent_delta"]) == Decimal("-1.00"), "补贴 75/25 共担", str(adj))
            ok(sum(Decimal(adj[k]) for k in ("merchant_delta", "platform_delta", "agent_delta",
                                             "rider_delta", "tax_delta")) == 0, "补贴五方和为 0")

            # ---- 9. 争议仲裁闭环 ----
            st, r = _req(base, "POST", "/api/v1/disputes/open", {
                "dispute_id": "D_1", "order_id": "O_GW", "merchant_id": "M_2",
                "freeze_amount": "30.00", "currency": "EUR", "reason": "claim",
                "opened_at": "2026-03-04T10:00:00Z", "recorded_at": "2026-03-04T10:00:01Z"})
            ok(st == 200 and r.get("status") == "OPEN", "立案冻结", str(r))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_2"})
            ok(Decimal(bal["frozen_balance"]) == Decimal("30.00"), "frozen=30", str(bal))
            st, r = _req(base, "POST", "/api/v1/disputes/D_1/resolve", {
                "event_id": "EDR_1", "verdict": "SPLIT_LIABILITY", "penalty_total": "20.00",
                "merchant_penalty_ratio": "0.80", "occurred_at": "2026-03-05T10:00:00Z",
                "recorded_at": "2026-03-05T10:00:01Z"})
            ok(st == 200 and r.get("verdict") == "SPLIT_LIABILITY", "仲裁结案", str(r))
            st, d = _req(base, "GET", "/api/v1/disputes/D_1", headers={"X-Actor-Id": "M_2"})
            ok(d.get("frozen_amount") == "0.00" and d.get("penalty_total") == "20.00", "结案详情", str(d))
            st, lg = _req(base, "GET", "/api/v1/orgs/M_2/ledger", headers={"X-Actor-Id": "AG_2"})
            dp = [e for e in lg["entries"] if e["entry_type"] == "DISPUTE_PENALTY"]
            ok(len(dp) == 1 and Decimal(dp[0]["merchant_delta"]) == Decimal("-16.00")
               and Decimal(dp[0]["agent_delta"]) == Decimal("-4.00")
               and Decimal(dp[0]["platform_delta"]) == Decimal("20.00"), "SPLIT 80/20 罚没分录", str(dp))
            ok(sum(Decimal(dp[0][k]) for k in ("merchant_delta", "platform_delta", "agent_delta",
                                               "rider_delta", "tax_delta")) == 0, "罚没三和为 0")
            # 越权
            st, _ = _req(base, "GET", "/api/v1/disputes/D_1", headers={"X-Actor-Id": "M_1"})
            ok(st == 403, "争议越权 403")

            # ---- 10. VAS 穿仓 -> debt，release 自动冲抵，clawback 收尾 ----
            st, r = _req(base, "POST", "/api/v1/value-added/charge", {
                "charge_id": "VAS_1", "merchant_id": "M_2", "country": "DE", "currency": "EUR",
                "service_type": "AD_BOOST", "amount_ex_tax": "100.00", "tax_rate": "0.19",
                "occurred_at": "2026-03-06T10:00:00Z", "recorded_at": "2026-03-06T10:00:01Z"})
            ok(st == 200 and r.get("total_charged") == "119.00", "增值扣费 119", str(r))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_2"})
            ok(Decimal(bal["debt_balance"]) > 0 and Decimal(bal["available_balance"]) == 0,
               "扣穿入 debt 且 available=0", str(bal))
            # 新增完单（担保期 2 天）到期释放自动冲抵欠款
            _req(base, "POST", "/api/v1/orders/create", order("O_PAY", "S_2", "R_1", CART2, "113.00",
                                                              at="2026-03-07T10:00:00Z"))
            complete(base, "O_PAY", at="2026-03-07T11:00:00Z")
            st, r = _req(base, "POST", "/api/v1/debt/clawback", {
                "clawback_id": "CLW_1", "merchant_id": "M_2", "currency": "EUR",
                "recorded_at": "2026-03-20T10:00:00Z"})
            ok(st == 200 and Decimal(r.get("remaining_debt", "0")) == 0, "clawback 清零欠款", str(r))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_2"})
            ok(Decimal(bal["debt_balance"]) == 0 and Decimal(bal["available_balance"]) > 0,
               "追偿后欠款归零恢复可用", str(bal))
            st, r2 = _req(base, "POST", "/api/v1/debt/clawback", {
                "clawback_id": "CLW_1", "merchant_id": "M_2", "currency": "EUR",
                "recorded_at": "2026-03-20T10:00:00Z"})
            ok(r2.get("duplicate") is True, "clawback 幂等", str(r2))

            # ---- 11. 月度阶梯回补 ----
            st, r = _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_FEB", "country": "DE", "period": "2026-02",
                "settled_at": "2026-02-28T23:59:00Z", "recorded_at": "2026-02-28T23:59:05Z"})
            ok(st == 200, "bracket settle", str(r))
            st, r = _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_FEB2", "country": "DE", "period": "2026-02",
                "settled_at": "2026-02-28T23:59:00Z", "recorded_at": "2026-02-28T23:59:05Z"})
            ok(r.get("adjusted_merchants_count") == 0, "无变化不再回补", str(r))
            st, r = _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_FEB", "country": "DE", "period": "2026-02",
                "settled_at": "2026-02-28T23:59:00Z", "recorded_at": "2026-02-28T23:59:05Z"})
            ok(r.get("duplicate") is True, "bracket 幂等重放", str(r))

            # ---- 12. 报表 ----
            st, lg = _req(base, "GET", "/api/v1/orgs/AG_2/ledger", headers={"X-Actor-Id": "HQ"})
            ok(st == 200 and lg.get("entry_count", 0) >= 4, "组织账本汇总", str(lg.get("entry_count")))
            eur = lg["totals_by_currency"].get("EUR", {})
            ok("merchant_delta" in eur, "账本分币种五方合计", str(eur))
            st, rs = _req(base, "GET", "/api/v1/riders/R_1/statement?currency=EUR",
                          headers={"X-Actor-Id": "AG_1"})
            ok(st == 200 and rs.get("completed_orders_count", 0) >= 3
               and Decimal(rs.get("total_earned", "0")) > 0, "骑手对账单", str(rs))
            st, iv = _req(base, "GET",
                          "/api/v1/merchants/M_2/invoices/preview?period=2026-03&currency=EUR",
                          headers={"X-Actor-Id": "M_2"})
            ok(st == 200 and Decimal(iv.get("value_added_fees_ex_tax", "0")) == Decimal("100.00")
               and Decimal(iv.get("value_added_tax", "0")) == Decimal("19.00"), "税票预览 VAS", str(iv))
            st, _ = _req(base, "GET", "/api/v1/orgs/AG_2/ledger", headers={"X-Actor-Id": "AG_1"})
            ok(st == 403, "账本越权 403")
            st, _ = _req(base, "GET", "/api/v1/riders/R_1/statement?currency=EUR",
                         headers={"X-Actor-Id": "AG_2"})
            ok(st == 403, "骑手单越权 403")

            # ---- 13. 退款乱序暂存 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_STG/refunds", {
                "event_id": "ER_STG", "refund_id": "RF_STG", "reason": "GOODWILL",
                "refund_items_amount": "1.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "1.00",
                "refunded_at": "2026-04-02T10:00:00Z", "recorded_at": "2026-04-02T10:00:01Z"})
            ok(st == 202 and r.get("status") == "PENDING_ORDER", "退款早到暂存", str(r))
            _req(base, "POST", "/api/v1/orders/create", order("O_STG", "S_1", "R_1", CART2, "113.00",
                                                             at="2026-04-01T10:00:00Z"))
            st, r = complete(base, "O_STG", at="2026-04-02T11:00:00Z")
            ok(st == 200, "完单触发暂存退款回冲", str(r.get("status")))
            st, lst = _req(base, "GET", "/api/v1/orders/O_STG/refunds", headers={"X-Actor-Id": "HQ"})
            ok(lst.get("refund_count") == 1, "暂存退款已应用", str(lst))

            # ---- 14. 故障注入原子回滚（退款链路） ----
            st, r = _req(base, "POST", "/api/v1/orders/O_GW/refunds", {
                "event_id": "ER_FAULT", "refund_id": "RF_FAULT", "reason": "ORDER_ABORTED",
                "refund_items_amount": "10.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "10.00",
                "refunded_at": "2026-03-10T10:00:00Z", "recorded_at": "2026-03-10T10:00:01Z"},
                headers={"X-Fault-After-Writes": "1"})
            ok(st == 500 and r.get("error") == "FAULT_INJECTED", "退款注入 500", str((st, r)))
            st, lst = _req(base, "GET", "/api/v1/orders/O_GW/refunds", headers={"X-Actor-Id": "HQ"})
            ok(all(x["refund_id"] != "RF_FAULT" for x in lst.get("refunds", [])),
               "注入后无残留退款", str(lst))

            print(f"\n[SELF-R2] pass={CHECKS['pass']} fail={CHECKS['fail']}")
            return 0 if CHECKS["fail"] == 0 else 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
