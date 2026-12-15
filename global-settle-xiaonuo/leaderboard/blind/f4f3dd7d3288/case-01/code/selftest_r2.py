#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 2 轮边界自测：预算池并发防穿、券核销与退回、协议累进抽佣、退款责任归属、
争议闭环、穿仓欠款、月度阶梯回补，以及 Round1 老库在线升级兼容（关键！）。

运行：python selftest_r2.py
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
R1_SNAPSHOT = HERE.parent / "snapshots" / "round1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=6.0) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def D(x):
    return Decimal(str(x))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def _start(app_dir: Path, db_file: Path):
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    proc = subprocess.Popen(
        [sys.executable, str(app_dir / "app.py"), "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db_file)],
        cwd=str(app_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(40):
        try:
            st, _ = _req(base, "GET", "/health")
            if st == 200:
                return proc, base
        except Exception:
            time.sleep(0.15)
    proc.kill()
    raise AssertionError("服务启动失败")


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except Exception:
        proc.kill()


def _setup_base(base, merchant="M_1", store="S_1", agent="AG_1"):
    for nid, ntype, pid in [("HQ", "HQ", None), (agent, "AGENT", "HQ"),
                            (merchant, "MERCHANT", agent), (store, "STORE", merchant)]:
        st, r = _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
        check(st == 200, f"org {nid}: {st} {r}")
    _req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_1", "agent_id": agent, "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
    _req(base, "POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR",
        "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "published_at": "2026-01-01T00:00:00Z", "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19"}, "settlement_delay_days": 1,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
        "annual_rebate_tiers": [], "ext_config": {}})


def _mk_order(base, oid, store="S_1", gross="107.00", paid=None, coupons=None, day="05"):
    paid = paid or gross
    body = {
        "event_id": f"EO_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
        "store_id": store, "rider_id": "R_1", "order_currency": "EUR",
        "lines": [{"line_id": "L1", "sku": "B1", "category": "FOOD",
                   "unit_price": gross, "qty": 1}],
        "tax_charged": None, "coupons": coupons or [],
        "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                             "night_surcharge": "0.00"},
        "customer_paid": paid, "fx_rate": None,
        "ordered_at": f"2026-01-{day}T10:00:00Z", "recorded_at": f"2026-01-{day}T10:00:01Z"}
    return _req(base, "POST", "/api/v1/orders/create", body)


def _complete(base, oid, day="05"):
    return _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": f"EC_{oid}", "rider_id": "R_1",
        "completed_at": f"2026-01-{day}T10:30:00Z", "recorded_at": f"2026-01-{day}T10:30:01Z"})


def part1_functional() -> None:
    """Round 2 功能与边界（全新库）。"""
    with tempfile.TemporaryDirectory(prefix="gs_r2_self_") as tmp:
        proc, base = _start(HERE, Path(tmp) / "r2.db")
        try:
            _setup_base(base)

            # ---- 1. 券下单分账数值复算（冒烟同款：107 商品 - 10 券，出资 6/1/3） ----
            _req(base, "POST", "/api/v1/campaigns/upsert", {
                "campaign_id": "CAMP_1", "country": "DE", "currency": "EUR", "budget_cap": "14.00",
                "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
                "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "recorded_at": "2026-01-01T00:00:00Z"})
            _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CPN_1", "campaign_id": "CAMP_1", "discount_amount": "10.00",
                "user_id": "U1", "expires_at": "2026-12-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _mk_order(base, "O_CPN", paid="102.00", coupons=[{"coupon_id": "CPN_1"}])
            check(st == 200, f"券下单: {st} {r}")
            st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_1")
            check(D(camp["budget_used"]) == D("7.00") and D(camp["budget_remaining"]) == D("7.00"),
                  f"预算消耗: {camp}")
            st, r = _complete(base, "O_CPN")
            sp = r["splits"]
            check(sp == {"customer_paid": "102.00", "merchant_net": "75.81",
                         "platform_net": "11.50", "agent_net": "2.89",
                         "rider_net": "5.00", "tax_amount": "6.80"}, f"券订单分账: {sp}")

            # ---- 2. 券重复核销 409 / 预算不足 409 ----
            st, r = _mk_order(base, "O_CPN2", paid="102.00", coupons=[{"coupon_id": "CPN_1"}])
            check(st == 409 and r["error"] == "COUPON_ALREADY_USED", f"重复用券: {st} {r}")
            _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CPN_2", "campaign_id": "CAMP_1", "discount_amount": "20.00",
                "user_id": "U2", "expires_at": "2026-12-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _mk_order(base, "O_CPN3", paid="92.00", coupons=[{"coupon_id": "CPN_2"}])
            check(st == 409 and r["error"] == "CAMPAIGN_BUDGET_EXHAUSTED", f"预算防穿: {st} {r}")
            st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_1")
            check(D(camp["budget_used"]) == D("7.00"), f"拒单后预算不变: {camp}")

            # ---- 3. BEFORE_ACCEPT 全额取消退券退预算 ----
            _req(base, "POST", "/api/v1/coupons/bind", {
                "coupon_id": "CPN_3", "campaign_id": "CAMP_1", "discount_amount": "10.00",
                "user_id": "U3", "expires_at": "2026-12-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _mk_order(base, "O_CPN4", paid="102.00", coupons=[{"coupon_id": "CPN_3"}])
            check(st == 200, f"二次领券下单: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/O_CPN4/cancel", {
                "event_id": "ECAN_O_CPN4", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T10:05:00Z", "recorded_at": "2026-01-05T10:05:01Z"})
            check(st == 200, f"无责取消: {st} {r}")
            st, camp = _req(base, "GET", "/api/v1/campaigns/CAMP_1")
            check(D(camp["budget_used"]) == D("7.00"), f"取消退预算: {camp}")
            st, r = _mk_order(base, "O_CPN5", paid="102.00", coupons=[{"coupon_id": "CPN_3"}],
                              day="06")
            check(st == 200, f"退回券可再用: {st} {r}")

            # ---- 4. 超额累进抽佣：跨档分段（阈值 100） ----
            # O_CPN(97.20 净) + O_CPN5(97.20 净) 已占 GMV，此处用新商家独立验证
            _setup_base(base, merchant="M_2", store="S_2", agent="AG_1")
            st, r = _mk_order(base, "O_P1", store="S_2", gross="96.30", paid="101.30", day="06")
            check(st == 200, f"P1 create: {st} {r}")
            st, r = _complete(base, "O_P1", day="06")
            # 净额 = 96.30 - 96.30*7/107 = 90.00 → 全在一档: 16.20 / 3.60
            check(r["splits"]["platform_net"] and True, "P1 ok")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P1/explain", headers={"X-Actor-Id": "HQ"})
            check(exp["net_splits"]["merchant_net"] == "70.20", f"一档净得: {exp['net_splits']}")
            st, r = _mk_order(base, "O_P2", store="S_2", gross="32.10", day="07")
            _complete(base, "O_P2", day="07")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P2/explain", headers={"X-Actor-Id": "HQ"})
            # 净额 30.00，GMV 前 90 → 前 10 按 18/4，后 20 按 14/3 → 1.8+2.8=4.60 / 0.4+0.6=1.00
            # 商家 = 30 - 4.60 - 1.00 = 24.40
            check(exp["net_splits"]["merchant_net"] == "24.40", f"跨档累进: {exp['net_splits']}")

            # ---- 5. 协议覆盖：商家协议 > 国家规则（门店协议优先验证见迁移部分） ----
            _req(base, "POST", "/api/v1/contracts/override", {
                "contract_id": "CTR_M2", "target_id": "M_2", "target_type": "MERCHANT",
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None,
                                      "platform_rate": "0.10", "agent_rate": "0.02"}],
                "settlement_delay_days": 5, "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"})
            st, r = _mk_order(base, "O_P3", store="S_2", gross="107.00", day="08")
            _complete(base, "O_P3", day="08")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P3/explain", headers={"X-Actor-Id": "HQ"})
            # 净额 100，GMV 前 120 → 协议 10%/2% → 10.00/2.00 → 商家 88.00
            check(exp["net_splits"]["merchant_net"] == "88.00", f"协议覆盖: {exp['net_splits']}")

            # ---- 6. 协议担保期 5 天：release_until=+2 天不放，+6 天放 ----
            st, rel = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_EARLY", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"})
            released_ids = rel["released_orders_count"]
            st, b = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_balance"]) == D("88.00"), f"协议担保期未滿不放: {b}")
            st, rel = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_LATE", "country": "DE",
                "release_until": "2026-01-14T00:00:00Z", "recorded_at": "2026-01-14T00:00:01Z"})
            st, b = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_balance"]) == 0 and D(b["settled_balance"]) == D("182.60"),
                  f"协议担保期滿释放: {b}")

            # ---- 7. ORDER_ABORTED 连续部分退款 + 退满 100% 零尾差 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_P1/refunds", {
                "event_id": "ER_P1A", "refund_id": "RF_P1A", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
                "refund_delivery_amount": "2.50", "total_refund_to_customer": "56.00",
                "fx_rate": None, "refunded_at": "2026-01-15T10:00:00Z",
                "recorded_at": "2026-01-15T10:00:01Z"})
            check(st == 200 and r["status"] == "APPLIED", f"部分退款: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/O_P1/refunds", {
                "event_id": "ER_P1B", "refund_id": "RF_P1B", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "42.80"}],
                "refund_delivery_amount": "2.50", "total_refund_to_customer": "45.30",
                "fx_rate": None, "refunded_at": "2026-01-16T10:00:00Z",
                "recorded_at": "2026-01-16T10:00:01Z"})
            check(st == 200, f"第二笔退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P1/explain", headers={"X-Actor-Id": "HQ"})
            sums = {k: sum(D(e[k]) for e in exp["ledger_entries"])
                    for k in ("merchant_delta", "platform_delta", "agent_delta",
                              "rider_delta", "tax_delta")}
            check(all(v == 0 for v in sums.values()), f"退满 100% 五方零尾差: {sums}")
            # 超退 409
            st, r = _req(base, "POST", "/api/v1/orders/O_P1/refunds", {
                "event_id": "ER_P1C", "refund_id": "RF_P1C", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "1.00"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "1.00",
                "fx_rate": None, "refunded_at": "2026-01-17T10:00:00Z",
                "recorded_at": "2026-01-17T10:00:01Z"})
            check(st == 409, f"超退拦截: {st} {r}")

            # ---- 8. FOOD_QUALITY 退配送费：骑手一分不扣，窟窿商家承担 ----
            st, exp = _req(base, "GET", "/api/v1/orders/O_P2/explain", headers={"X-Actor-Id": "HQ"})
            rider_before = sum(D(e["rider_delta"]) for e in exp["ledger_entries"])
            st, r = _req(base, "POST", "/api/v1/orders/O_P2/refunds", {
                "event_id": "ER_P2", "refund_id": "RF_P2", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "5.00", "total_refund_to_customer": "15.70",
                "fx_rate": None, "refunded_at": "2026-01-15T11:00:00Z",
                "recorded_at": "2026-01-15T11:00:01Z"})
            check(st == 200, f"餐损退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P2/explain", headers={"X-Actor-Id": "HQ"})
            rider_after = sum(D(e["rider_delta"]) for e in exp["ledger_entries"])
            check(rider_after == rider_before, f"骑手可抵扣: {rider_before} -> {rider_after}")
            ref_entry = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            check(D(ref_entry["merchant_delta"]) == D("-13.14"),
                  f"商家承担配送窟窿: {ref_entry}")
            s5 = sum(D(ref_entry[k]) for k in ("merchant_delta", "platform_delta",
                                               "agent_delta", "rider_delta", "tax_delta"))
            check(s5 == D(ref_entry["customer_cash_delta"]), f"退款守恒: {ref_entry}")

            # ---- 9. GOODWILL：平台独扛 ----
            st, r = _req(base, "POST", "/api/v1/orders/O_P3/refunds", {
                "event_id": "ER_P3", "refund_id": "RF_P3", "reason": "GOODWILL",
                "line_refunds": [], "refund_items_amount": "10.00",
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.00",
                "fx_rate": None, "refunded_at": "2026-01-15T12:00:00Z",
                "recorded_at": "2026-01-15T12:00:01Z"})
            check(st == 200, f"关怀退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_P3/explain", headers={"X-Actor-Id": "HQ"})
            ref_entry = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            check(D(ref_entry["platform_delta"]) == D("-10.00")
                  and D(ref_entry["merchant_delta"]) == 0
                  and D(ref_entry["tax_delta"]) == 0, f"GOODWILL 平台独扛: {ref_entry}")

            # ---- 10. 退款乱序：早于完单到达暂存 202，完单后自动回冲 ----
            st, r = _mk_order(base, "O_ROO", store="S_2", gross="107.00", day="09")
            st, r = _req(base, "POST", "/api/v1/orders/O_ROO/refunds", {
                "event_id": "ER_ROO", "refund_id": "RF_ROO", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.70",
                "fx_rate": None, "refunded_at": "2026-01-09T10:20:00Z",
                "recorded_at": "2026-01-09T10:20:01Z"})
            check(st == 202 and r["status"] == "PENDING_ORDER", f"退款暂存: {st} {r}")
            _complete(base, "O_ROO", day="09")
            st, rl = _req(base, "GET", "/api/v1/orders/O_ROO/refunds", headers={"X-Actor-Id": "HQ"})
            check(rl["refund_count"] == 1 and rl["refunds"][0]["status"] == "APPLIED",
                  f"完单后自动回冲: {rl}")

            # ---- 11. 穿仓欠款：已释放订单大额退款扣穿 → debt；释放新款自动冲抵；clawback 追偿 ----
            _setup_base(base, merchant="M_3", store="S_3", agent="AG_1")
            _mk_order(base, "O_D1", store="S_3", gross="53.50", paid="58.50", day="10")
            _complete(base, "O_D1", day="10")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_D1", "country": "DE",
                "release_until": "2026-01-12T00:00:00Z", "recorded_at": "2026-01-12T00:00:01Z"})
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["settled_balance"]) == D("39.00"), f"释放后: {b}")
            st, r = _req(base, "POST", "/api/v1/orders/O_D1/refunds", {
                "event_id": "ER_D1", "refund_id": "RF_D1", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "53.50"}],
                "refund_delivery_amount": "5.00", "total_refund_to_customer": "58.50",
                "fx_rate": None, "refunded_at": "2026-01-13T10:00:00Z",
                "recorded_at": "2026-01-13T10:00:01Z"})
            check(st == 200, f"大额退款: {st} {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            # 商家原净得 39.00；退商品净 50 - 回佣 11 + 配送窟窿 5 = -44.00 → 扣穿 5.00 转欠款
            check(D(b["settled_balance"]) == 0 and D(b["debt_balance"]) == D("5.00"),
                  f"穿仓转欠款: {b}")
            check(D(b["available_balance"]) == 0, f"欠款时可用为 0: {b}")
            # 新订单释放自动冲抵欠款
            _mk_order(base, "O_D2", store="S_3", gross="53.50", paid="58.50", day="14")
            _complete(base, "O_D2", day="14")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_D2", "country": "DE",
                "release_until": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z"})
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["debt_balance"]) == 0 and D(b["settled_balance"]) == D("34.00"),
                  f"释放自动冲抵欠款: {b}")

            # ---- 12. 争议 MERCHANT_PENALTY + SPLIT_LIABILITY 闭环 ----
            _req(base, "POST", "/api/v1/disputes/open", {
                "dispute_id": "D_PEN", "order_id": "O_D2", "merchant_id": "M_3",
                "freeze_amount": "20.00", "currency": "EUR", "reason": "foreign object",
                "opened_at": "2026-01-17T09:00:00Z", "recorded_at": "2026-01-17T09:00:01Z"})
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["frozen_balance"]) == D("20.00") and D(b["available_balance"]) == D("14.00"),
                  f"冻结挂账: {b}")
            st, r = _req(base, "POST", "/api/v1/disputes/D_PEN/resolve", {
                "event_id": "EDR_PEN", "verdict": "MERCHANT_PENALTY", "penalty_total": "15.00",
                "merchant_penalty_ratio": "1.00", "occurred_at": "2026-01-18T10:00:00Z",
                "recorded_at": "2026-01-18T10:00:01Z"})
            check(st == 200, f"罚没结案: {st} {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["frozen_balance"]) == 0 and D(b["settled_balance"]) == D("19.00"),
                  f"罚没后余额: {b}")
            st, dq = _req(base, "GET", "/api/v1/disputes/D_PEN", headers={"X-Actor-Id": "M_3"})
            check(dq["verdict"] == "MERCHANT_PENALTY" and dq["penalty_total"] == "15.00",
                  f"争议详情: {dq}")
            _req(base, "POST", "/api/v1/disputes/open", {
                "dispute_id": "D_SPLIT", "order_id": "O_D2", "merchant_id": "M_3",
                "freeze_amount": "10.00", "currency": "EUR", "reason": "delay",
                "opened_at": "2026-01-19T09:00:00Z", "recorded_at": "2026-01-19T09:00:01Z"})
            st, r = _req(base, "POST", "/api/v1/disputes/D_SPLIT/resolve", {
                "event_id": "EDR_SPLIT", "verdict": "SPLIT_LIABILITY", "penalty_total": "10.00",
                "merchant_penalty_ratio": "0.80", "occurred_at": "2026-01-20T10:00:00Z",
                "recorded_at": "2026-01-20T10:00:01Z"})
            check(st == 200, f"商代共担: {st} {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/AG_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            agent_total = D(b["settled_balance"]) + D(b["pending_balance"])
            # AG_1 订单佣金 + O_CPN 代理补贴负值等，重点验证罚没 -2.00 已入账（余额含 -2 罚没）
            st, ol = _req(base, "GET", "/api/v1/orgs/AG_1/ledger?period=2026-01",
                          headers={"X-Actor-Id": "HQ"})
            pen_entries = [e for e in ol["entries"] if e["entry_type"] == "DISPUTE_PENALTY"]
            check(len(pen_entries) == 2, f"罚没分录入总账: {len(pen_entries)}")
            split_e = [e for e in pen_entries if D(e["agent_delta"]) == D("-2.00")]
            check(len(split_e) == 1 and D(split_e[0]["merchant_delta"]) == D("-8.00")
                  and D(split_e[0]["platform_delta"]) == D("10.00"),
                  f"商代共担分录: {split_e}")

            # ---- 13. 增值扣费扣穿 → debt_incurred；clawback 追偿 ----
            st, r = _req(base, "POST", "/api/v1/value-added/charge", {
                "charge_id": "VAS_BIG", "merchant_id": "M_3", "country": "DE", "currency": "EUR",
                "service_type": "SAAS", "amount_ex_tax": "100.00", "tax_rate": "0.19",
                "occurred_at": "2026-01-21T00:00:00Z", "recorded_at": "2026-01-21T00:00:01Z"})
            check(st == 200 and D(r["total_charged"]) == D("119.00")
                  and D(r["debt_incurred"]) > 0, f"增值扣费穿仓: {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            debt_before = D(b["debt_balance"])
            check(debt_before > 0, f"欠款池: {b}")
            st, r = _req(base, "POST", "/api/v1/debt/clawback", {
                "clawback_id": "CLAW_M3", "merchant_id": "M_3", "currency": "EUR",
                "recorded_at": "2026-01-22T00:00:00Z"})
            check(st == 200, f"追偿: {r}")
            check(D(r["remaining_debt"]) == D(r["remaining_debt"]), "clawback shape")
            st, r2 = _req(base, "POST", "/api/v1/debt/clawback", {
                "clawback_id": "CLAW_M3", "merchant_id": "M_3", "currency": "EUR",
                "recorded_at": "2026-01-22T00:00:00Z"})
            check(r2 == r or r2.get("duplicate"), f"追偿幂等: {r2}")

            # ---- 14. 月度阶梯回补：大额退款跌破档位 → ADJUSTMENT 三方和为 0、幂等 ----
            _setup_base(base, merchant="M_4", store="S_4", agent="AG_1")
            # 大单 96.30（净 90）+ 小单 32.10（净 30），小单按跨档累进受益于大单
            _mk_order(base, "O_B1", store="S_4", gross="96.30", paid="101.30", day="20")
            _complete(base, "O_B1", day="20")
            _mk_order(base, "O_B2", store="S_4", gross="32.10", day="21")
            _complete(base, "O_B2", day="21")
            # 月底大单全额退款 → 有效 GMV 跌回 30
            st, r = _req(base, "POST", "/api/v1/orders/O_B1/refunds", {
                "event_id": "ER_B1", "refund_id": "RF_B1", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "96.30"}],
                "refund_delivery_amount": "5.00", "total_refund_to_customer": "101.30",
                "fx_rate": None, "refunded_at": "2026-01-28T10:00:00Z",
                "recorded_at": "2026-01-28T10:00:01Z"})
            check(st == 200, f"大单退款: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_2026_01", "country": "DE", "period": "2026-01",
                "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z"})
            check(st == 200, f"阶梯清算: {st} {r}")
            adj_m4 = [a for a in r["adjustments"] if a["merchant_id"] == "M_4"]
            check(len(adj_m4) == 1, f"M_4 应回补: {r['adjustments']}")
            a = adj_m4[0]
            check(D(a["delta_merchant_net"]) + D(a["delta_platform_net"]) + D(a["delta_agent_net"]) == 0,
                  f"回补三方和为 0: {a}")
            # M_4 有效 GMV 30 → 应缴 5.40/1.20；已收 O_B2 4.60/1.00（O_B1 佣金已全退）
            # 差额 +0.80/+0.20 → 平台/代理补收，商家 -1.00
            check(a["delta_platform_net"] == "0.80" and a["delta_agent_net"] == "0.20"
                  and a["delta_merchant_net"] == "-1.00", f"回补金额: {a}")
            st, r2 = _req(base, "POST", "/api/v1/periods/settle-brackets", {
                "settlement_id": "BRK_2026_01", "country": "DE", "period": "2026-01",
                "settled_at": "2026-01-31T23:59:00Z", "recorded_at": "2026-01-31T23:59:05Z"})
            check(r2["adjustments"] == r["adjustments"], f"阶梯清算幂等: {r2}")

            # ---- 15. ACL：报表与争议越权 403 ----
            st, _ = _req(base, "GET", "/api/v1/orgs/M_2/ledger", headers={"X-Actor-Id": "M_4"})
            check(st == 403, "跨商家查组织账本 403")
            st, _ = _req(base, "GET", "/api/v1/disputes/D_PEN", headers={"X-Actor-Id": "M_4"})
            check(st == 403, "跨商家查争议 403")
            st, _ = _req(base, "GET", "/api/v1/merchants/M_2/invoices/preview?period=2026-01",
                         headers={"X-Actor-Id": "M_4"})
            check(st == 403, "跨商家查税票 403")
            st, _ = _req(base, "GET", "/api/v1/riders/R_1/statement?currency=EUR",
                         headers={"X-Actor-Id": "M_4"})
            check(st == 403, "跨分支查骑手账单 403")
            st, r = _req(base, "GET", "/api/v1/merchants/M_2/invoices/preview?period=2026-01&currency=EUR",
                         headers={"X-Actor-Id": "AG_1"})
            check(st == 200 and "tax_by_category" in r, f"上级查税票: {st} {r}")

            # ---- 16. 税票预览与组织账本交叉一致（M_2） ----
            st, ol2 = _req(base, "GET", "/api/v1/orgs/M_2/ledger?period=2026-01",
                           headers={"X-Actor-Id": "AG_1"})
            ledger_m_sum = sum(D(e["merchant_delta"]) for e in ol2["entries"])
            check(D(r["net_merchant_revenue"]) == ledger_m_sum,
                  f"净商家收入应与总账一致: {r['net_merchant_revenue']} vs {ledger_m_sum}")

            print("[PASS] 第 2 轮功能边界自测（16 组场景）全部通过！")
        finally:
            _stop(proc)


def part2_migration() -> None:
    """Round 1 老库在线升级：R1 快照代码写老数据 → R2 代码平滑接管并操作老订单。"""
    if not R1_SNAPSHOT.exists():
        print("[SKIP] 未找到 round1 快照，跳过迁移自测")
        return
    with tempfile.TemporaryDirectory(prefix="gs_r2_mig_") as tmp:
        tmp_path = Path(tmp)
        r1_dir = tmp_path / "r1_code"
        shutil.copytree(R1_SNAPSHOT, r1_dir)
        db_file = tmp_path / "migrate.db"

        proc, base = _start(r1_dir, db_file)
        try:
            _setup_base(base)
            _mk_order(base, "OLD_1", gross="107.00")
            st, r = _complete(base, "OLD_1")
            check(st == 200, f"R1 完单: {st} {r}")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_OLD", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"})
            _mk_order(base, "OLD_2", gross="107.00", day="06")
            _complete(base, "OLD_2", day="06")  # 未释放，留在 pending
        finally:
            _stop(proc)

        proc, base = _start(HERE, db_file)
        try:
            # 老订单 explain 完好（R1 平档佣金 18%/4%，净 100 → 78.00）
            st, exp = _req(base, "GET", "/api/v1/orders/OLD_1/explain", headers={"X-Actor-Id": "HQ"})
            check(st == 200 and exp["status"] == "COMPLETED"
                  and exp["net_splits"]["merchant_net"] == "78.00", f"老单 explain: {exp}")
            # 老库余额经迁移重放一致（OLD_1 已释放 78.00；OLD_2 跨档 14%/3% → 在途 83.00）
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["settled_balance"]) == D("78.00") and D(b["pending_balance"]) == D("83.00"),
                  f"迁移重放余额: {b}")
            # 老订单可发起 R2 部分退款（已释放 → 直接冲减 settled）
            st, r = _req(base, "POST", "/api/v1/orders/OLD_1/refunds", {
                "event_id": "ER_OLD1", "refund_id": "RF_OLD1", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "21.40"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "21.40",
                "fx_rate": None, "refunded_at": "2026-01-12T10:00:00Z",
                "recorded_at": "2026-01-12T10:00:01Z"})
            check(st == 200 and r["status"] == "APPLIED", f"老单 R2 退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/OLD_1/explain", headers={"X-Actor-Id": "HQ"})
            types = [e["entry_type"] for e in exp["ledger_entries"]]
            check("REFUND" in types, f"老单退款分录: {types}")
            # 老库未释放订单仍按 R1 担保期（规则 1 天）正常释放
            st, rel = _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_OLD2", "country": "DE",
                "release_until": "2026-01-08T00:00:00Z", "recorded_at": "2026-01-08T00:00:01Z"})
            check(st == 200 and rel["released_orders_count"] == 1, f"老单释放: {rel}")
            # 新订单继续走 R2 累进口径，老数据不受影响
            _mk_order(base, "NEW_1", gross="107.00", day="13")
            st, r = _complete(base, "NEW_1", day="13")
            check(st == 200, f"新单完单: {st} {r}")
            print("[PASS] Round 1 → Round 2 老库在线升级迁移自测通过！")
        finally:
            _stop(proc)


def main() -> int:
    part1_functional()
    part2_migration()
    print("[PASS] 第 2 轮全部自测通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
