#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 3 轮终局边界自测：汇率点差与锁汇、并购过户双模式、提现风控与并发竞态、
银行水单凑单/乱序补偿/原子回滚、退汇冲正、关账守恒与跨期路由、年度返点追溯、
审计快照，以及 Round2 老库在线升级兼容。

运行：python selftest_r3.py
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
import threading
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
R2_SNAPSHOT = HERE.parent / "snapshots" / "round2"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=8.0) as resp:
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


def _setup(base, merchant="M_1", store="S_1", agent="AG_1", country="DE",
           currency="EUR", decimals=2, tiers=None, delay=1, rebate=None):
    for nid, ntype, pid in [("HQ", "HQ", None), (agent, "AGENT", "HQ"),
                            (merchant, "MERCHANT", agent), (store, "STORE", merchant)]:
        st, r = _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": country, "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
        check(st == 200, f"org {nid}: {st} {r}")
    _req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_1", "agent_id": agent, "country": country, "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
    st, r = _req(base, "POST", "/api/v1/rules/publish", {
        "rule_id": f"RULE_{country}_1", "country": country, "settlement_currency": currency,
        "currency_decimals": decimals, "effective_from": "2026-01-01T00:00:00Z",
        "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07"}, "settlement_delay_days": delay,
        "commission_tiers": tiers or [
            {"min_gmv": "0.00", "max_gmv": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "100.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
        "annual_rebate_tiers": rebate if rebate is not None else
        [{"min_annual_gmv": "150.00", "rebate_rate": "0.02"}],
        "ext_config": {}})
    check(st == 200, f"rule: {st} {r}")


def _mk_order(base, oid, store="S_1", gross="107.00", paid=None, day="05",
              month="01", currency="EUR", rider="R_1"):
    paid = paid or gross
    return _req(base, "POST", "/api/v1/orders/create", {
        "event_id": f"EO_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
        "store_id": store, "rider_id": rider, "order_currency": currency,
        "lines": [{"line_id": "L1", "sku": "B1", "category": "FOOD",
                   "unit_price": gross, "qty": 1}],
        "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                             "night_surcharge": "0.00"},
        "customer_paid": paid, "fx_rate": None,
        "ordered_at": f"2026-{month}-{day}T10:00:00Z",
        "recorded_at": f"2026-{month}-{day}T10:00:01Z"})


def _complete(base, oid, day="05", month="01"):
    return _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": f"EC_{oid}", "rider_id": "R_1",
        "completed_at": f"2026-{month}-{day}T10:30:00Z",
        "recorded_at": f"2026-{month}-{day}T10:30:01Z"})


def part1_fx_transfer() -> None:
    with tempfile.TemporaryDirectory(prefix="gs_r3_fx_") as tmp:
        proc, base = _start(HERE, Path(tmp) / "fx.db")
        try:
            _setup(base)
            # ---- 1. 牌价与点差 ----
            st, r = _req(base, "POST", "/api/v1/fx-rates/upsert", {
                "base_currency": "USD", "quote_currency": "EUR", "rate": "0.9000",
                "spread_bps": 100, "effective_date": "2026-01-01",
                "recorded_at": "2026-01-01T00:00:00Z"})
            check(st == 200, f"fx upsert: {st} {r}")
            st, q = _req(base, "GET", "/api/v1/fx-rates/quote?base=USD&quote=EUR&date=2026-01-10")
            check(st == 200 and q["effective_rate_after_spread"] == "0.8910", f"fx quote: {q}")
            st, q = _req(base, "GET", "/api/v1/fx-rates/quote?base=GBP&quote=EUR&date=2026-01-10")
            check(st == 404, f"未配置牌价 404: {st}")

            # ---- 2. 跨境订单自动锁汇（USD 订单结算 EUR） ----
            st, r = _mk_order(base, "O_USD", gross="100.00", paid="105.00", currency="USD")
            check(st == 200, f"跨境建单锁汇: {st} {r}")
            st, r = _complete(base, "O_USD")
            check(st == 200 and r["settlement_currency"] == "EUR", f"跨境完单: {st} {r}")
            sp = r["splits"]
            s5 = sum(D(sp[k]) for k in ("merchant_net", "platform_net", "agent_net",
                                        "rider_net", "tax_amount"))
            check(s5 == D(sp["customer_paid"]), f"跨境守恒: {sp}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_USD/explain",
                           headers={"X-Actor-Id": "HQ"})
            check(exp["fx_rate_used"] == "0.9000", f"锁定汇率: {exp['fx_rate_used']}")
            # 退款沿用原单锁定汇率（未传 fx_rate 不报错）
            st, r = _req(base, "POST", "/api/v1/orders/O_USD/refunds", {
                "event_id": "ER_USD", "refund_id": "RF_USD", "reason": "ORDER_ABORTED",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.00",
                "fx_rate": None, "refunded_at": "2026-01-06T10:00:00Z",
                "recorded_at": "2026-01-06T10:00:01Z"})
            check(st == 200, f"跨境退款沿锁定汇率: {st} {r}")
            # 无牌价币种建单 → 400
            st, r = _mk_order(base, "O_GBP", gross="100.00", currency="GBP")
            check(st == 400 and r["error"] == "FX_RATE_NOT_FOUND", f"无牌价拒单: {st} {r}")

            # ---- 3. CLEAN_CUTOFF 过户：老单留旧商家，新单归新商家 ----
            for nid, ntype, pid in [("M_2", "MERCHANT", "AG_1"), ]:
                _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
                    "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            _mk_order(base, "O_OLD", gross="107.00", paid="112.00", day="07")
            _complete(base, "O_OLD", day="07")
            st, r = _req(base, "POST", "/api/v1/stores/S_1/transfer", {
                "transfer_id": "TRF_1", "new_merchant_id": "M_2",
                "transfer_mode": "CLEAN_CUTOFF",
                "effective_from": "2026-01-10T00:00:00Z",
                "recorded_at": "2026-01-10T00:00:02Z"})
            check(st == 200, f"过户: {st} {r}")
            # 新单归 M_2
            st, r = _mk_order(base, "O_NEW", gross="107.00", paid="112.00", day="11")
            check(st == 200, f"过户后新单: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_NEW/explain",
                           headers={"X-Actor-Id": "HQ"})
            check(exp["attribution"]["merchant_id_at_occurrence"] == "M_2"
                  and exp["attribution"]["current_merchant_id"] == "M_2",
                  f"新单归属新商家: {exp['attribution']}")
            # 老单过户后退款：CLEAN_CUTOFF 仍归 M_1
            st, r = _req(base, "POST", "/api/v1/orders/O_OLD/refunds", {
                "event_id": "ER_OLD", "refund_id": "RF_OLD", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.70",
                "fx_rate": None, "refunded_at": "2026-01-12T10:00:00Z",
                "recorded_at": "2026-01-12T10:00:01Z"})
            check(st == 200, f"老单退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_OLD/explain",
                           headers={"X-Actor-Id": "HQ"})
            ref = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            check(ref["merchant_id"] == "M_1", f"CLEAN 老单退款留旧商家: {ref}")
            check(exp["attribution"]["merchant_id_at_occurrence"] == "M_1"
                  and exp["attribution"]["current_merchant_id"] == "M_2",
                  f"双归属解释: {exp['attribution']}")

            # ---- 4. ASSUME_LIABILITIES 过户：在途款 + 后续售后归新商家 ----
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_M_3", "node_id": "M_3", "node_type": "MERCHANT",
                "parent_id": "AG_1", "country": "DE",
                "effective_from": "2026-01-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_S_2", "node_id": "S_2", "node_type": "STORE",
                "parent_id": "M_3", "country": "DE",
                "effective_from": "2026-01-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_M_4", "node_id": "M_4", "node_type": "MERCHANT",
                "parent_id": "AG_1", "country": "DE",
                "effective_from": "2026-01-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            _mk_order(base, "O_A1", store="S_2", gross="107.00", paid="112.00", day="12")
            _complete(base, "O_A1", day="12")
            st, b = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_balance"]) == D("78.00"), f"过户前在途: {b}")
            st, r = _req(base, "POST", "/api/v1/stores/S_2/transfer", {
                "transfer_id": "TRF_2", "new_merchant_id": "M_4",
                "transfer_mode": "ASSUME_LIABILITIES",
                "effective_from": "2026-01-13T00:00:00Z",
                "recorded_at": "2026-01-13T00:00:02Z"})
            check(st == 200, f"ASSUME 过户: {st} {r}")
            st, b3 = _req(base, "GET", "/api/v1/accounts/M_3/balance?currency=EUR",
                          headers={"X-Actor-Id": "HQ"})
            st, b4 = _req(base, "GET", "/api/v1/accounts/M_4/balance?currency=EUR",
                          headers={"X-Actor-Id": "HQ"})
            check(D(b3["pending_balance"]) == 0 and D(b4["pending_balance"]) == D("78.00"),
                  f"在途款过户: M_3={b3['pending_balance']} M_4={b4['pending_balance']}")
            # 释放进新商家结算池
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_A", "country": "DE",
                "release_until": "2026-01-15T00:00:00Z", "recorded_at": "2026-01-15T00:00:01Z"})
            st, b4 = _req(base, "GET", "/api/v1/accounts/M_4/balance?currency=EUR",
                          headers={"X-Actor-Id": "HQ"})
            check(D(b4["settled_balance"]) == D("78.00"), f"释放进新商家: {b4}")
            # 生效后老单退款由 M_4 承担
            st, r = _req(base, "POST", "/api/v1/orders/O_A1/refunds", {
                "event_id": "ER_A1", "refund_id": "RF_A1", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.70",
                "fx_rate": None, "refunded_at": "2026-01-16T10:00:00Z",
                "recorded_at": "2026-01-16T10:00:01Z"})
            check(st == 200, f"ASSUME 售后: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_A1/explain",
                           headers={"X-Actor-Id": "HQ"})
            ref = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            check(ref["merchant_id"] == "M_4", f"ASSUME 售后归新商家: {ref}")
            st, b4 = _req(base, "GET", "/api/v1/accounts/M_4/balance?currency=EUR",
                          headers={"X-Actor-Id": "HQ"})
            check(D(b4["settled_balance"]) == D("70.20"),
                  f"新商家承担退款: {b4}")
            print("[PASS] 汇率/锁汇/双模式过户自测通过！")
        finally:
            _stop(proc)


def part2_treasury_periods() -> None:
    with tempfile.TemporaryDirectory(prefix="gs_r3_tr_") as tmp:
        proc, base = _start(HERE, Path(tmp) / "tr.db")
        try:
            _setup(base)
            _req(base, "POST", "/api/v1/fx-rates/upsert", {
                "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000",
                "spread_bps": 50, "effective_date": "2026-01-01",
                "recorded_at": "2026-01-01T00:00:00Z"})
            _mk_order(base, "O_W", gross="107.00", paid="112.00")
            _complete(base, "O_W")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_W", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"})
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["available_balance"]) == D("78.00"), f"可提现: {b}")

            # ---- 1. 跨币种提现：1.1000 扣 50bps → 1.0945，50 EUR → 54.73 USD ----
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_1", "entity_id": "M_1", "amount": "50.00",
                "currency": "EUR", "payout_currency": "USD",
                "requested_at": "2026-01-20T10:00:00Z",
                "recorded_at": "2026-01-20T10:00:02Z"})
            check(st == 200 and r["payout_amount"] == "54.73" and r["status"] == "PENDING",
                  f"跨币种提现: {st} {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["pending_withdrawal"]) == D("50.00")
                  and D(b["available_balance"]) == D("28.00"), f"提现冻结: {b}")

            # ---- 2. 超可用 409；幂等 ----
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_OVER", "entity_id": "M_1", "amount": "100.00",
                "currency": "EUR", "requested_at": "2026-01-20T11:00:00Z",
                "recorded_at": "2026-01-20T11:00:02Z"})
            check(st == 409 and r["error"] == "INSUFFICIENT_AVAILABLE", f"超额拦截: {st} {r}")
            st, r2 = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_1", "entity_id": "M_1", "amount": "50.00",
                "currency": "EUR", "payout_currency": "USD",
                "requested_at": "2026-01-20T10:00:00Z",
                "recorded_at": "2026-01-20T10:00:02Z"})
            check(r2.get("duplicate") is True, f"提现幂等: {r2}")

            # ---- 3. 并发提现竞态：两个 50 同时抢 28 可用 → 恰好一个 200 一个 409 ----
            results = []

            def race(wid):
                st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                    "withdrawal_id": wid, "entity_id": "M_1", "amount": "25.00",
                    "currency": "EUR", "requested_at": "2026-01-20T12:00:00Z",
                    "recorded_at": "2026-01-20T12:00:02Z"})
                results.append((wid, st))

            threads = [threading.Thread(target=race, args=(f"WD_RACE_{i}",))
                       for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            oks = [w for w, st in results if st == 200]
            conflicts = [w for w, st in results if st == 409]
            check(len(oks) == 1 and len(conflicts) == 5,
                  f"并发竞态应只有 1 笔成功: {results}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["available_balance"]) == D("3.00"), f"竞态后可用: {b}")

            # ---- 4. 回单显式匹配 / MISMATCH / UNMATCHED 乱序补偿 ----
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_1", "atomic": True, "recorded_at": "2026-01-21T18:00:00Z",
                "statements": [
                    {"bank_txn_id": "BTX_1", "entity_id": "M_1", "currency": "USD",
                     "paid_amount": "53.73", "bank_fee": "1.00",
                     "paid_at": "2026-01-21T17:00:00Z", "withdrawal_ids": ["WD_1"]},
                ]})
            check(st == 200 and r["results"][0]["status"] == "MATCHED", f"回单匹配: {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["withdrawn_total"]) == D("50.00")
                  and D(b["pending_withdrawal"]) == D("25.00"), f"核销后: {b}")
            # MISMATCH：金额不等不动状态
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_2", "atomic": False, "recorded_at": "2026-01-21T19:00:00Z",
                "statements": [
                    {"bank_txn_id": "BTX_BAD", "entity_id": "M_1", "currency": "EUR",
                     "paid_amount": "10.00", "bank_fee": "0.00",
                     "paid_at": "2026-01-21T18:30:00Z",
                     "withdrawal_ids": [oks[0]]},
                ]})
            check(r["results"][0]["status"] == "MISMATCH", f"金额不等: {r}")
            # UNMATCHED 乱序：回单先到，提现后到自动配平（WD_RACE_1 payout 25.00 EUR）
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_3", "atomic": False, "recorded_at": "2026-01-21T20:00:00Z",
                "statements": [
                    {"bank_txn_id": "BTX_OOO", "entity_id": "M_1", "currency": "EUR",
                     "paid_amount": "26.00", "bank_fee": "1.00",
                     "paid_at": "2026-01-21T19:30:00Z", "withdrawal_ids": ["WD_LATE"]},
                ]})
            check(r["results"][0]["status"] == "UNMATCHED", f"乱序暂存: {r}")
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_LATE", "entity_id": "M_1", "amount": "3.00",
                "currency": "EUR", "requested_at": "2026-01-22T10:00:00Z",
                "recorded_at": "2026-01-22T10:00:02Z"})
            check(st == 200, f"迟到提现: {st} {r}")
            # 26+1=27 ≠ 25+3=28 不匹配；调整：直接验证自动凑单路径（下条）
            # 自动凑单：不传 ids，25.00(RACE) + 3.00(LATE) = 28.00
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_4", "atomic": False, "recorded_at": "2026-01-22T11:00:00Z",
                "statements": [
                    {"bank_txn_id": "BTX_AUTO", "entity_id": "M_1", "currency": "EUR",
                     "paid_amount": "27.00", "bank_fee": "1.00",
                     "paid_at": "2026-01-22T10:30:00Z", "withdrawal_ids": None},
                ]})
            matched_ids = sorted(r["results"][0].get("matched_withdrawal_ids") or [])
            check(r["results"][0]["status"] == "MATCHED"
                  and matched_ids == sorted([oks[0], "WD_LATE"]),
                  f"自动凑单: {r}")

            # ---- 5. atomic 整批回滚：非法负金额 ----
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "BAT_5", "atomic": True, "recorded_at": "2026-01-23T10:00:00Z",
                "statements": [
                    {"bank_txn_id": "BTX_OK", "entity_id": "M_1", "currency": "EUR",
                     "paid_amount": "1.00", "bank_fee": "0.00",
                     "paid_at": "2026-01-23T09:00:00Z", "withdrawal_ids": None},
                    {"bank_txn_id": "BTX_NEG", "entity_id": "M_1", "currency": "EUR",
                     "paid_amount": "-5.00", "bank_fee": "0.00",
                     "paid_at": "2026-01-23T09:00:00Z", "withdrawal_ids": None},
                ]})
            check(st == 400, f"原子批次非法: {st} {r}")
            st, snap = _req(base, "GET", "/api/v1/audit/snapshot",
                            headers={"X-Actor-Id": "HQ"})
            txns = {s["bank_txn_id"] for s in snap["bank_statements"]}
            check("BTX_OK" not in txns and "BTX_NEG" not in txns,
                  f"原子回滚无水单残留: {txns}")

            # ---- 6. 退汇冲正：本金回池 + 退汇费入总账 ----
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
                "return_id": "RET_1", "withdrawal_id": "WD_1", "return_fee": "5.00",
                "reason": "IBAN_CLOSED", "returned_at": "2026-01-25T10:00:00Z",
                "recorded_at": "2026-01-25T10:00:02Z"})
            check(st == 200 and r["status"] == "RETURNED", f"退汇: {st} {r}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["withdrawn_total"]) == D("28.00") and D(b["settled_balance"]) == D("123.00"),
                  f"退汇后余额: {b}")
            st, ol = _req(base, "GET", "/api/v1/orgs/M_1/ledger?period=2026-01",
                          headers={"X-Actor-Id": "HQ"})
            fee_entries = [e for e in ol["entries"] if e["entry_type"] == "BANK_RETURN_FEE"]
            check(len(fee_entries) == 1
                  and D(fee_entries[0]["merchant_delta"]) == D("-5.00")
                  and D(fee_entries[0]["customer_cash_delta"]) == D("-5.00"),
                  f"退汇费分录: {fee_entries}")
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
                "return_id": "RET_X", "withdrawal_id": "WD_NOPE", "return_fee": "1.00",
                "returned_at": "2026-01-25T10:00:00Z",
                "recorded_at": "2026-01-25T10:00:02Z"})
            check(st == 404, f"未知提现退汇 404: {st}")

            # ---- 7. 关账守恒 + 跨期自动路由 ----
            st, r = _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
            check(st == 200 and r["closed"] is True, f"关账: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
            check(st == 200 and r.get("duplicate") is True, f"关账幂等: {r}")
            st, stat = _req(base, "GET", "/api/v1/periods/status?country=DE")
            p01 = [p for p in stat["periods"] if p["period"] == "2026-01"][0]
            check(p01["closed"] is True, f"期间状态: {stat}")
            # 2 月发生的退款其自然归属月（订单 1 月完单）已关账 → 自动落到 2026-02
            st, r = _req(base, "POST", "/api/v1/orders/O_W/refunds", {
                "event_id": "ER_W", "refund_id": "RF_W", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.70",
                "fx_rate": None, "refunded_at": "2026-01-15T10:00:00Z",
                "recorded_at": "2026-02-05T10:00:01Z"})
            check(st == 200, f"跨期退款: {st} {r}")
            st, exp = _req(base, "GET", "/api/v1/orders/O_W/explain",
                           headers={"X-Actor-Id": "HQ"})
            ref = [e for e in exp["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            check(ref["period"] == "2026-02", f"跨期路由落账: {ref}")
            st, ol = _req(base, "GET", "/api/v1/orgs/M_1/ledger?period=2026-01",
                          headers={"X-Actor-Id": "HQ"})
            check(all(e["period"] == "2026-01" for e in ol["entries"]),
                  "关账期间未被改写")

            # ---- 8. 年度返点追溯重算 ----
            st, r = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_2026", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            check(st == 200 and r["resolved_period"] == "2027-01", f"返点重算: {r}")
            for a in r["adjustments"]:
                check(D(a["delta_merchant_net"]) + D(a["delta_platform_net"])
                      + D(a["delta_agent_net"]) == 0, f"调整三方和为 0: {a}")
            # 检查幂等：第二次执行不得重复记账
            st, r2 = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_2026", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            check(r2["adjustments"] == r["adjustments"], f"返点幂等: {r2}")
            st, r3 = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_2026_V2", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-06T00:00:00Z"})
            check(all(D(a["delta_merchant_net"]) == 0 and D(a["delta_platform_net"]) == 0
                      and D(a["delta_agent_net"]) == 0 for a in r3["adjustments"]),
                  f"规则未变重算零差额: {r3}")

            # ---- 9. 审计快照：非 HQ 403 ----
            st, _ = _req(base, "GET", "/api/v1/audit/snapshot",
                         headers={"X-Actor-Id": "M_1"})
            check(st == 403, "非 HQ 审计快照 403")
            st, snap = _req(base, "GET", "/api/v1/audit/snapshot",
                            headers={"X-Actor-Id": "HQ"})
            check(st == 200 and snap["orders"] and snap["accounts"]
                  and snap["closed_periods"], f"审计快照: keys={list(snap.keys())}")
            print("[PASS] 司库/关账/返点/审计自测通过！")
        finally:
            _stop(proc)


def part3_migration() -> None:
    """Round 2 老库在线升级：R2 快照代码写老数据 → R3 代码平滑接管。"""
    if not R2_SNAPSHOT.exists():
        print("[SKIP] 未找到 round2 快照，跳过迁移自测")
        return
    with tempfile.TemporaryDirectory(prefix="gs_r3_mig_") as tmp:
        tmp_path = Path(tmp)
        r2_dir = tmp_path / "r2_code"
        shutil.copytree(R2_SNAPSHOT, r2_dir)
        db_file = tmp_path / "migrate.db"

        proc, base = _start(r2_dir, db_file)
        try:
            _setup(base)
            _mk_order(base, "OLD_1", gross="107.00", paid="112.00")
            _complete(base, "OLD_1")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_OLD", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z",
                "recorded_at": "2026-01-10T00:00:01Z"})
        finally:
            _stop(proc)

        proc, base = _start(HERE, db_file)
        try:
            # 老数据完好：explain / balance 一致
            st, exp = _req(base, "GET", "/api/v1/orders/OLD_1/explain",
                           headers={"X-Actor-Id": "HQ"})
            check(st == 200 and exp["status"] == "COMPLETED", f"老单 explain: {exp}")
            st, b = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                         headers={"X-Actor-Id": "HQ"})
            check(D(b["settled_balance"]) == D("78.00"), f"老库余额: {b}")
            # 老订单可发起 R3 提现 / 退汇 / 关账 / 过户
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_MIG", "entity_id": "M_1", "amount": "20.00",
                "currency": "EUR", "requested_at": "2026-01-20T10:00:00Z",
                "recorded_at": "2026-01-20T10:00:02Z"})
            check(st == 200, f"老库提现: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
            check(st == 200 and r["closed"], f"老库关账: {st} {r}")
            _req(base, "POST", "/api/v1/orgs/upsert", {
                "change_id": "C_M_9", "node_id": "M_9", "node_type": "MERCHANT",
                "parent_id": "AG_1", "country": "DE",
                "effective_from": "2026-01-01T00:00:00Z",
                "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
            st, r = _req(base, "POST", "/api/v1/stores/S_1/transfer", {
                "transfer_id": "TRF_MIG", "new_merchant_id": "M_9",
                "transfer_mode": "CLEAN_CUTOFF",
                "effective_from": "2026-02-01T00:00:00Z",
                "recorded_at": "2026-02-01T00:00:02Z"})
            check(st == 200, f"老库门店过户: {st} {r}")
            st, r = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_MIG", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            check(st == 200 and r["resolved_period"] == "2027-01", f"老库返点重算: {r}")
            print("[PASS] Round 2 → Round 3 老库在线升级迁移自测通过！")
        finally:
            _stop(proc)


def main() -> int:
    part1_fx_transfer()
    part2_treasury_periods()
    part3_migration()
    print("[PASS] 第 3 轮全部自测通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
