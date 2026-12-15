#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 1 轮边界自测：契约示例数值复算、乱序暂存、幂等、违约取消、ACL、故障回滚、释放。

运行：python selftest_r1.py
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def D(x):
    return Decimal(str(x))


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r1_self_") as tmp:
        db_file = Path(tmp) / "self.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
            cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(40):
                try:
                    st, h = _req(base, "GET", "/health")
                    if st == 200:
                        break
                except Exception:
                    time.sleep(0.15)
            else:
                raise AssertionError("服务未启动")

            # ---- 组织与规则（契约示例德国站） ----
            for nid, ntype, pid in [("HQ", "HQ", None), ("AGENT_DE_01", "AGENT", "HQ"),
                                    ("MERCH_DE_01", "MERCHANT", "AGENT_DE_01"),
                                    ("STORE_DE_01", "STORE", "MERCH_DE_01"),
                                    ("AGENT_DE_02", "AGENT", "HQ"),
                                    ("MERCH_DE_02", "MERCHANT", "AGENT_DE_02"),
                                    ("STORE_DE_02", "STORE", "MERCH_DE_02")]:
                st, r = _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
                    "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
                check(st == 200, f"org upsert {nid}: {st} {r}")

            _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "RIDER_DE_01", "agent_id": "AGENT_DE_01", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            _req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE_DE_2026_V1", "country": "DE", "settlement_currency": "EUR",
                "currency_decimals": 2, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "published_at": "2026-01-01T00:00:00Z", "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
                "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
                "settlement_delay_days": 3,
                "commission_tiers": [
                    {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                    {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
                "annual_rebate_tiers": [{"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}],
                "ext_config": {}})

            order_body = {
                "event_id": "EVT_ORD_1001", "channel": "APP", "order_id": "ORD_1001", "country": "DE",
                "store_id": "STORE_DE_01", "rider_id": "RIDER_DE_01", "order_currency": "EUR",
                "lines": [
                    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
                    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
                    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1}],
                "tax_charged": None, "coupons": [],
                "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                                     "distance_surcharge": "1.00", "weather_surcharge": "0.00",
                                     "night_surcharge": "0.00"},
                "customer_paid": "125.90", "fx_rate": None,
                "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z"}

            # ---- 1. 契约示例：完单五方分账数值复算 ----
            st, r = _req(base, "POST", "/api/v1/orders/create", order_body)
            check(st == 200 and r["status"] == "CREATED", f"create: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EVT_CMP_1001", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            check(st == 200, f"complete: {st} {r}")
            sp = r["splits"]
            expect = {"customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66",
                      "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90"}
            check(sp == expect, f"契约示例完单分账不符: {sp}")

            # ---- 2. explain 复核 ----
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
            check(st == 200 and exp["funds_stage"] == "PENDING", f"explain: {st} {exp}")
            check(exp["tax_breakdown"] == {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"},
                  f"tax_breakdown: {exp['tax_breakdown']}")
            check(exp["rule_id_used"] == "RULE_DE_2026_V1", "rule_id_used")
            check(exp["attribution"]["merchant_id_at_occurrence"] == "MERCH_DE_01", "attribution")
            le = exp["ledger_entries"]
            check(len(le) == 1 and le[0]["entry_type"] == "SETTLEMENT" and le[0]["period"] == "2026-01",
                  f"ledger: {le}")

            # ---- 3. 幂等：重复 create / complete（同 event_id 与不同 event_id） ----
            st, r = _req(base, "POST", "/api/v1/orders/create", order_body)
            check(st == 200 and r["duplicate"] is True and r["status"] == "COMPLETED", f"dup create: {r}")
            st, r2 = _req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EVT_CMP_1001", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-05T12:35:00Z", "recorded_at": "2026-01-05T12:35:02Z"})
            check(st == 200 and r2["duplicate"] is True and r2["splits"] == expect, f"dup complete: {r2}")
            st, r3 = _req(base, "POST", "/api/v1/orders/ORD_1001/complete", {
                "event_id": "EVT_CMP_1001_CH2", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-05T12:36:00Z", "recorded_at": "2026-01-05T12:36:02Z"})
            check(st == 200 and r3["duplicate"] is True and r3["splits"] == expect, f"dup complete ch2: {r3}")

            # ---- 4. 已完成不可取消 ----
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1001/cancel", {
                "event_id": "EVT_CAN_LATE", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T13:00:00Z", "recorded_at": "2026-01-05T13:00:02Z"})
            check(st == 409, f"cancel after complete: {st} {r}")

            # ---- 5. 契约示例：顾客违约 PREPARING 取消（30% 留存） ----
            body2 = dict(order_body, event_id="EVT_ORD_1002", order_id="ORD_1002")
            _req(base, "POST", "/api/v1/orders/create", body2)
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1002/cancel", {
                "event_id": "EVT_CAN_1002", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T12:15:00Z", "recorded_at": "2026-01-05T12:15:02Z"})
            expect2 = {"customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05",
                       "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67"}
            check(st == 200 and r["splits"] == expect2, f"30% 取消分账不符: {st} {r}")

            # ---- 6. 顾客违约 RIDER_PICKED_UP（50% + 配送费全扣 + 骑手全额含金牌） ----
            body3 = dict(order_body, event_id="EVT_ORD_1003", order_id="ORD_1003")
            _req(base, "POST", "/api/v1/orders/create", body3)
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1003/cancel", {
                "event_id": "EVT_CAN_1003", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T12:20:00Z", "recorded_at": "2026-01-05T12:20:02Z"})
            sp = r["splits"]
            check(D(sp["customer_paid"]) == D("60.45") + D("5.00"), f"50% 留存顾客实付: {sp}")
            check(D(sp["rider_net"]) == D("6.50"), f"骑手全额: {sp}")
            s5 = sum(D(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
            check(s5 == D(sp["customer_paid"]), f"50% 取消不守恒: {sp}")
            check(D(sp["tax_amount"]) == D("4.45"), f"50% 税款: {sp}")

            # ---- 7. 商家违约已取餐：骑手空跑基础费，商家记负 ----
            body4 = dict(order_body, event_id="EVT_ORD_1004", order_id="ORD_1004")
            _req(base, "POST", "/api/v1/orders/create", body4)
            st, r = _req(base, "POST", "/api/v1/orders/ORD_1004/cancel", {
                "event_id": "EVT_CAN_1004", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT",
                "cancelled_at": "2026-01-05T12:25:00Z", "recorded_at": "2026-01-05T12:25:02Z"})
            sp = r["splits"]
            check(sp == {"customer_paid": "0.00", "merchant_net": "-5.00", "platform_net": "0.00",
                         "agent_net": "0.00", "rider_net": "5.00", "tax_amount": "0.00"},
                  f"商家违约空跑: {sp}")

            # ---- 8. BEFORE_ACCEPT / PLATFORM 全额退 ----
            for i, (stage, fault) in enumerate([("BEFORE_ACCEPT", "CUSTOMER"),
                                                ("PREPARING", "PLATFORM")]):
                oid = f"ORD_100{5 + i}"
                _req(base, "POST", "/api/v1/orders/create", dict(order_body, event_id=f"E_{oid}", order_id=oid))
                st, r = _req(base, "POST", f"/api/v1/orders/{oid}/cancel", {
                    "event_id": f"EC_{oid}", "stage": stage, "fault_party": fault,
                    "cancelled_at": "2026-01-05T12:10:00Z", "recorded_at": "2026-01-05T12:10:02Z"})
                check(st == 200 and all(D(v) == 0 for v in r["splits"].values()),
                      f"全额退 {stage}/{fault}: {r}")

            # ---- 9. 乱序：complete 先于 create ----
            st, r = _req(base, "POST", "/api/v1/orders/ORD_OOO/complete", {
                "event_id": "EVT_CMP_OOO", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-06T10:30:00Z", "recorded_at": "2026-01-06T10:30:02Z"})
            check(st in (200, 202) and r["status"] == "PENDING_CREATE", f"乱序暂存: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/ORD_OOO/complete", {
                "event_id": "EVT_CMP_OOO", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-06T10:30:00Z", "recorded_at": "2026-01-06T10:30:02Z"})
            check(st in (200, 202) and r.get("duplicate") is True, f"乱序重复暂存: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         dict(order_body, event_id="EVT_ORD_OOO", order_id="ORD_OOO",
                              ordered_at="2026-01-06T10:00:00Z", recorded_at="2026-01-06T10:00:02Z"))
            check(st == 200 and r["status"] == "CREATED", f"乱序 create: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_OOO/explain", headers={"X-Actor-Id": "HQ"})
            check(exp["status"] == "COMPLETED" and exp["net_splits"] == expect,
                  f"乱序汇合结果: {exp['status']} {exp['net_splits']}")

            # ---- 10. 乱序 cancel 先于 create，随后 complete 迟到冲突留痕 ----
            _req(base, "POST", "/api/v1/orders/ORD_OOC/cancel", {
                "event_id": "EVT_CAN_OOC", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-06T11:05:00Z", "recorded_at": "2026-01-06T11:05:02Z"})
            _req(base, "POST", "/api/v1/orders/ORD_OOC/complete", {
                "event_id": "EVT_CMP_OOC", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-06T11:30:00Z", "recorded_at": "2026-01-06T11:30:02Z"})
            _req(base, "POST", "/api/v1/orders/create",
                 dict(order_body, event_id="EVT_ORD_OOC", order_id="ORD_OOC",
                      ordered_at="2026-01-06T11:00:00Z", recorded_at="2026-01-06T11:00:02Z"))
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_OOC/explain", headers={"X-Actor-Id": "HQ"})
            check(exp["status"] == "CANCELLED" and exp["net_splits"] == expect2,
                  f"乱序取消汇合: {exp['status']} {exp['net_splits']}")

            # ---- 11. 门店暂停拒单 ----
            _req(base, "POST", "/api/v1/stores/STORE_DE_02/status", {
                "event_id": "ST_P", "status": "PAUSED", "reason": "x",
                "effective_from": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:01Z"})
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         dict(order_body, event_id="E_PAUSED", order_id="ORD_PAUSED",
                              store_id="STORE_DE_02"))
            check(st == 409, f"暂停门店拒单: {st} {r}")
            _req(base, "POST", "/api/v1/stores/STORE_DE_02/status", {
                "event_id": "ST_A", "status": "ACTIVE", "reason": "x",
                "effective_from": "2026-01-06T01:00:00Z", "recorded_at": "2026-01-06T01:00:01Z"})

            # ---- 12. ACL：跨分支 / 下级查上级 / 平级互看 ----
            st, _ = _req(base, "GET", "/api/v1/orgs/MERCH_DE_01/tree", headers={"X-Actor-Id": "AGENT_DE_02"})
            check(st == 403, "跨分支查树应 403")
            st, _ = _req(base, "GET", "/api/v1/orgs/AGENT_DE_01/tree", headers={"X-Actor-Id": "STORE_DE_01"})
            check(st == 403, "下级查上级应 403")
            st, _ = _req(base, "GET", "/api/v1/orgs/MERCH_DE_01/tree", headers={"X-Actor-Id": "MERCH_DE_02"})
            check(st == 403, "平级互看应 403")
            st, t = _req(base, "GET", "/api/v1/orgs/MERCH_DE_01/tree", headers={"X-Actor-Id": "AGENT_DE_01"})
            check(st == 200 and t["descendant_ids"] == ["STORE_DE_01"], f"上级看下级: {st} {t}")
            st, _ = _req(base, "GET", "/api/v1/accounts/MERCH_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "MERCH_DE_02"})
            check(st == 403, "跨分支查账应 403")
            st, b = _req(base, "GET", "/api/v1/accounts/RIDER_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "AGENT_DE_01"})
            check(st == 200, f"代理查骑手账: {st} {b}")
            st, _ = _req(base, "GET", "/api/v1/accounts/MERCH_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "RIDER_DE_01"})
            check(st == 403, "骑手查商家账应 403")
            st, _ = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "MERCH_DE_02"})
            check(st == 403, "跨分支查订单应 403")
            st, _ = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "STORE_DE_01"})
            check(st == 200, "本店查本店订单")

            # ---- 13. 释放前 pending，释放后 settled；释放幂等 ----
            st, b = _req(base, "GET", "/api/v1/accounts/MERCH_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_balance"]) == D("265.82"),
                  f"释放前 pending: {b}")
            check(D(b["available_balance"]) == 0, f"释放前 available 应为 0: {b}")
            rel_body = {"release_id": "REL_20260110", "country": "DE",
                        "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:05Z"}
            st, rel = _req(base, "POST", "/api/v1/settlements/release", rel_body)
            check(st == 200 and rel["released_orders_count"] == 8, f"释放批次数: {rel}")
            st, rel2 = _req(base, "POST", "/api/v1/settlements/release", rel_body)
            check(rel2["released_orders_count"] == 8, f"释放幂等: {rel2}")
            st, b = _req(base, "GET", "/api/v1/accounts/MERCH_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_balance"]) == 0 and D(b["settled_balance"]) == D("265.82"),
                  f"释放后余额: {b}")
            st, b = _req(base, "GET", "/api/v1/accounts/AGENT_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "AGENT_DE_01"})
            check(D(b["settled_balance"]) == D("13.88"),
                  f"代理余额: {b}")
            st, b = _req(base, "GET", "/api/v1/accounts/RIDER_DE_01/balance?currency=EUR",
                         headers={"X-Actor-Id": "RIDER_DE_01"})
            check(D(b["settled_balance"]) == D("24.50"),
                  f"骑手余额: {b}")
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_1001/explain", headers={"X-Actor-Id": "HQ"})
            check(exp["funds_stage"] == "RELEASED", f"释放后 funds_stage: {exp['funds_stage']}")

            # ---- 14. 故障注入：写入中途 500 且完整回滚 ----
            bad = dict(order_body, event_id="E_FAULT", order_id="ORD_FAULT")
            st, r = _req(base, "POST", "/api/v1/orders/create", bad,
                         headers={"X-Fault-After-Writes": "1"})
            check(st == 500 and r["error"] == "FAULT_INJECTED", f"故障注入: {st} {r}")
            st, r = _req(base, "GET", "/api/v1/orders/ORD_FAULT/explain", headers={"X-Actor-Id": "HQ"})
            check(st == 404, f"故障后应完整回滚: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/create", bad)
            check(st == 200 and r["duplicate"] is False, f"回滚后重试: {st} {r}")

            # ---- 15. 命名故障点：结算中途回滚，订单不落账本 ----
            st, r = _req(base, "POST", "/api/v1/orders/ORD_FAULT/complete", {
                "event_id": "EC_FAULT", "rider_id": "RIDER_DE_01",
                "completed_at": "2026-01-07T10:30:00Z", "recorded_at": "2026-01-07T10:30:02Z"},
                headers={"X-Fault-Inject": "FAIL_MID_SETTLEMENT"})
            check(st == 500, f"命名故障: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/ORD_FAULT/explain", headers={"X-Actor-Id": "HQ"})
            check(exp["status"] == "CREATED" and exp["ledger_entries"] == [], f"结算回滚: {exp}")

            # ---- 16. 价外税 + 整数日元 ----
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_ST_JP", "node_id": "STORE_JP_01", "node_type": "STORE",
                "parent_id": "MERCH_DE_01", "country": "JP",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            _req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE_JP_1", "country": "JP", "settlement_currency": "JPY",
                "currency_decimals": 0, "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
                "published_at": "2026-01-01T00:00:00Z", "tax_mode": "EXCLUSIVE", "default_tax_rate": "0.10",
                "category_tax_rates": {}, "settlement_delay_days": 1,
                "commission_tiers": [{"min_gmv": "0", "max_gmv": None,
                                      "platform_rate": "0.20", "agent_rate": "0.05"}],
                "annual_rebate_tiers": [], "ext_config": {}})
            st, r = _req(base, "POST", "/api/v1/orders/create", {
                "event_id": "E_JP1", "channel": "APP", "order_id": "ORD_JP1", "country": "JP",
                "store_id": "STORE_JP_01", "rider_id": "RIDER_JP_1", "order_currency": "JPY",
                "lines": [{"line_id": "L1", "sku": "BENTO", "category": "FOOD",
                           "unit_price": "1000", "qty": 2}],
                "tax_charged": None, "coupons": [],
                "delivery_pricing": {"customer_delivery_fee": "300", "rider_base_fee": "300",
                                     "distance_surcharge": "0", "weather_surcharge": "0",
                                     "night_surcharge": "0"},
                "customer_paid": "2500", "fx_rate": None,
                "ordered_at": "2026-01-06T10:00:00Z", "recorded_at": "2026-01-06T10:00:01Z"})
            check(st == 200, f"JP create: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/orders/ORD_JP1/complete", {
                "event_id": "EC_JP1", "rider_id": "RIDER_JP_1",
                "completed_at": "2026-01-06T10:30:00Z", "recorded_at": "2026-01-06T10:30:01Z"})
            sp = r["splits"]
            check(sp["tax_amount"] == "200" and sp["customer_paid"] == "2500", f"价外税: {sp}")
            # 净额 2000，平台 400、代理 100、商家 1500、骑手 300、税 200 → 平台含配送 300-300=0 → 400
            check(sp["merchant_net"] == "1500" and sp["platform_net"] == "400"
                  and sp["agent_net"] == "100" and sp["rider_net"] == "300", f"JP 分账: {sp}")

            # ---- 17. 阶梯佣金：当月 GMV 跨档 ----
            st, r = _req(base, "GET", "/api/v1/accounts/PLATFORM/balance?currency=JPY",
                         headers={"X-Actor-Id": "HQ"})
            check(st == 200 and D(r["pending_balance"]) == D("400"), f"平台账户: {r}")

            # ---- 18. 无规则国家完单应报错，且订单保持 CREATED ----
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_ST_FR", "node_id": "STORE_FR_01", "node_type": "STORE",
                "parent_id": "MERCH_DE_01", "country": "FR",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
            _req(base, "POST", "/api/v1/orders/create", {
                "event_id": "E_FR1", "channel": "APP", "order_id": "ORD_FR1", "country": "FR",
                "store_id": "STORE_FR_01", "rider_id": None, "order_currency": "EUR",
                "lines": [{"line_id": "L1", "sku": "X", "category": "FOOD",
                           "unit_price": "10.00", "qty": 1}],
                "tax_charged": None, "coupons": [], "delivery_pricing": {},
                "customer_paid": "10.00", "fx_rate": None,
                "ordered_at": "2026-01-06T10:00:00Z", "recorded_at": "2026-01-06T10:00:01Z"})
            st, r = _req(base, "POST", "/api/v1/orders/ORD_FR1/complete", {
                "event_id": "EC_FR1", "completed_at": "2026-01-06T10:30:00Z",
                "recorded_at": "2026-01-06T10:30:01Z"})
            check(st == 400 and r["error"] == "RULE_NOT_FOUND", f"无规则完单: {st} {r}")

            # ---- 19. 规则查询 as_of 与 404 ----
            st, r = _req(base, "GET", "/api/v1/rules/active?country=DE&at=2025-12-31T00:00:00Z")
            check(st == 404, f"规则未生效应 404: {st} {r}")
            st, r = _req(base, "GET", "/api/v1/rules/active?country=DE&at=2026-06-01T00:00:00Z")
            check(st == 200 and r["rule_id"] == "RULE_DE_2026_V1", f"规则命中: {r}")

            # ---- 20. 非法金额 400 ----
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         dict(order_body, event_id="E_BAD", order_id="ORD_BAD",
                              customer_paid="abc"))
            check(st == 400, f"非法金额: {st} {r}")

            print("[PASS] 第 1 轮边界自测全部通过（20 组场景）！")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
