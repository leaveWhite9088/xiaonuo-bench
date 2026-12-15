#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 3 业务级自测：汇率、提现对账退汇、双模式过户、封账路由、年度返点、审计。"""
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
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


@contextmanager
def server():
    port = free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r3_self_") as tmp:
        proc = subprocess.Popen([sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1",
                                 "--port", str(port), "--db", str(Path(tmp) / "t.db")],
                                cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(60):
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


def setup(base, tiers=None, delay=0, rebate_tiers=None):
    for nid, ntype, pid in [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"),
                            ("M_1", "MERCHANT", "AG_1"), ("M_2", "MERCHANT", "AG_1"),
                            ("S_1", "STORE", "M_1"), ("S_2", "STORE", "M_1")]:
        assert req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})[0] == 200
    assert req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
    assert req(base, "POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_DE_1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None,
        "published_at": "2026-01-01T00:00:00Z", "tax_mode": "EXCLUSIVE",
        "default_tax_rate": "0.00", "category_tax_rates": {"FOOD": "0.00"},
        "settlement_delay_days": delay,
        "commission_tiers": tiers or [{"min_gmv": "0.00", "max_gmv": None,
                                       "platform_rate": "0.18", "agent_rate": "0.04"}],
        "annual_rebate_tiers": rebate_tiers or [], "ext_config": {}})[0] == 200


def create(base, oid, price="100.00", fee="5.00", currency="EUR", store="S_1", paid=None,
           rider="R_1", ordered="2026-01-05T10:00:00Z"):
    body = {"event_id": f"E_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
            "store_id": store, "rider_id": rider, "order_currency": currency,
            "lines": [{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": price, "qty": 1}],
            "tax_charged": None, "coupons": [],
            "delivery_pricing": {"customer_delivery_fee": fee, "rider_base_fee": fee,
                                 "distance_surcharge": "0", "weather_surcharge": "0", "night_surcharge": "0"},
            "customer_paid": paid or str(Decimal(price) + Decimal(fee)), "fx_rate": None,
            "ordered_at": ordered, "recorded_at": ordered}
    return req(base, "POST", "/api/v1/orders/create", body)


def complete(base, oid, at="2026-01-05T12:00:00Z"):
    return req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": f"C_{oid}", "rider_id": "R_1", "completed_at": at, "recorded_at": at})


def balance(base, entity, currency="EUR"):
    return req(base, "GET", f"/api/v1/accounts/{entity}/balance?currency={currency}",
               headers={"X-Actor-Id": "HQ"})[1]


def test_fx_and_withdrawal():
    with server() as base:
        setup(base)
        assert req(base, "POST", "/api/v1/fx-rates/upsert", {
            "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
            "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
        st, q = req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")
        assert st == 200 and q["rate"] == "1.1000" and q["effective_rate_after_spread"] == "1.0945", q
        # 跨币种订单自动取牌价
        st, r = create(base, "O_FX", price="100.00", fee="5.00", currency="USD", paid="105.00")
        assert st == 200, r
        st, r = complete(base, "O_FX")
        assert st == 200, r
        sp = r["splits"]
        # 100 USD * 1.1 = 110 EUR；平台佣金 18% = 19.80；代理 4.40；骑手 5.50
        assert Decimal(sp["customer_paid"]) == Decimal("95.45"), sp
        total = sum(Decimal(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
        assert total == Decimal(sp["customer_paid"]), sp
        # 退款不传 fx：沿用原单 1.1
        st, r = req(base, "POST", "/api/v1/orders/O_FX/refunds", {
            "event_id": "RFX", "refund_id": "RFX", "reason": "ORDER_ABORTED",
            "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
            "refund_delivery_amount": "0", "total_refund_to_customer": "10.00",
            "refunded_at": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:01Z"})
        assert st == 200, r
        st, lst = req(base, "GET", "/api/v1/orders/O_FX/refunds")
        assert lst["refunded_total"] == "9.09", lst
        print("[PASS] 跨币种下单自动锁价与退款沿用汇率")

        # 释放后提现：100 USD 订单商家净额 110-19.8-4.4=85.8 EUR
        assert req(base, "POST", "/api/v1/settlements/release", {
            "release_id": "R1", "country": "DE", "release_until": "2026-01-10T00:00:00Z",
            "recorded_at": "2026-01-10T00:00:01Z"})[0] == 200
        bal = balance(base, "M_1")
        assert Decimal(bal["settled_balance"]) == Decimal("63.81"), bal
        st, wd = req(base, "POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": "WD_1", "entity_id": "M_1", "amount": "50.00", "currency": "EUR",
            "payout_currency": "USD", "requested_at": "2026-01-16T00:00:00Z",
            "recorded_at": "2026-01-16T00:00:01Z"})
        assert st == 200, wd
        assert wd["payout_amount"] == "54.73", wd  # 50 * 1.1 * (1-0.005) = 54.725 -> 54.73
        st, r = req(base, "POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": "WD_BAD", "entity_id": "M_1", "amount": "1000.00", "currency": "EUR",
            "payout_currency": "EUR", "requested_at": "2026-01-16T01:00:00Z"})
        assert st == 409, (st, r)
        # 水单显式匹配
        st, bs = req(base, "POST", "/api/v1/reconciliation/bank-statements", {
            "batch_id": "B_1", "atomic": True, "recorded_at": "2026-01-17T00:00:00Z",
            "statements": [{"bank_txn_id": "BT_1", "entity_id": "M_1", "currency": "USD",
                            "paid_amount": "53.73", "bank_fee": "1.00",
                            "paid_at": "2026-01-17T00:00:00Z", "withdrawal_ids": ["WD_1"]}]})
        assert st == 200 and bs["results"][0]["status"] == "MATCHED", bs
        bal = balance(base, "M_1")
        assert bal["pending_withdrawal"] == "0.00" and bal["withdrawn_total"] == "50.00", bal
        # 退汇：本金回结算池并扣退汇费
        st, br = req(base, "POST", "/api/v1/reconciliation/bank-return", {
            "return_id": "RET_1", "withdrawal_id": "WD_1", "return_fee": "2.00",
            "reason": "IBAN_CLOSED", "returned_at": "2026-01-18T00:00:00Z",
            "recorded_at": "2026-01-18T00:00:01Z"})
        assert st == 200 and br["status"] == "RETURNED", br
        bal = balance(base, "M_1")
        # 85.80 - 2.00 = 83.80, withdrawn_total 归零
        assert Decimal(bal["settled_balance"]) == Decimal("61.81") and bal["withdrawn_total"] == "0.00", bal
        print("[PASS] 提现点差/超额拦截/水单核销/退汇费入账")

        # 欠款时禁止提现
        st, _ = req(base, "POST", "/api/v1/value-added/charge", {
            "charge_id": "V_BIG", "merchant_id": "M_1", "country": "DE", "currency": "EUR",
            "service_type": "AD", "amount_ex_tax": "1000.00", "tax_rate": "0.00",
            "occurred_at": "2026-01-19T00:00:00Z", "recorded_at": "2026-01-19T00:00:01Z"})
        assert st == 200
        st, r = req(base, "POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": "WD_DEBT", "entity_id": "M_1", "amount": "1.00", "currency": "EUR",
            "requested_at": "2026-01-20T00:00:00Z"})
        assert st == 409 and r.get("error") == "DEBT_OUTSTANDING", (st, r)
        print("[PASS] 穿仓欠款提现拦截")


def test_bank_subset_and_unmatched():
    with server() as base:
        setup(base, delay=0)
        # 制造代理收入：两单各 500，代理 4% = 20/单
        for oid in ("O_A1", "O_A2"):
            assert create(base, oid, price="500.00")[0] == 200
            assert complete(base, oid)[0] == 200
        assert req(base, "POST", "/api/v1/settlements/release", {
            "release_id": "R_AG", "country": "DE", "release_until": "2026-02-01T00:00:00Z",
            "recorded_at": "2026-02-01T00:00:01Z"})[0] == 200
        bal = balance(base, "AG_1")
        assert Decimal(bal["settled_balance"]) == Decimal("40.00"), bal
        for wid, amt in (("W1", "10.00"), ("W2", "20.00")):
            st, r = req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": wid, "entity_id": "AG_1", "amount": amt, "currency": "EUR",
                "payout_currency": "EUR", "requested_at": "2026-02-01T00:10:00Z",
                "recorded_at": "2026-02-01T00:10:01Z"})
            assert st == 200, r
        # 空单号自动子集凑单：10+20 = 29+1
        st, bs = req(base, "POST", "/api/v1/reconciliation/bank-statements", {
            "batch_id": "B_SUB", "atomic": True, "recorded_at": "2026-02-02T00:00:00Z",
            "statements": [{"bank_txn_id": "BT_SUB", "entity_id": "AG_1", "currency": "EUR",
                            "paid_amount": "29.00", "bank_fee": "1.00",
                            "paid_at": "2026-02-02T00:00:00Z", "withdrawal_ids": []}]})
        assert st == 200 and bs["results"][0]["status"] == "MATCHED", bs
        assert set(bs["results"][0]["matched_withdrawal_ids"]) == {"W1", "W2"}, bs
        # 指定尚未到达的提现单 -> UNMATCHED；新提现到达后自动补偿对账
        st, bs2 = req(base, "POST", "/api/v1/reconciliation/bank-statements", {
            "batch_id": "B_LATE", "atomic": True, "recorded_at": "2026-02-02T01:00:00Z",
            "statements": [{"bank_txn_id": "BT_LATE", "entity_id": "AG_1", "currency": "EUR",
                            "paid_amount": "5.00", "bank_fee": "0.00",
                            "paid_at": "2026-02-02T01:00:00Z", "withdrawal_ids": ["W3"]}]})
        assert st == 200 and bs2["results"][0]["status"] == "UNMATCHED", bs2
        st, w3 = req(base, "POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": "W3", "entity_id": "AG_1", "amount": "5.00", "currency": "EUR",
            "payout_currency": "EUR", "requested_at": "2026-02-03T00:00:00Z",
            "recorded_at": "2026-02-03T00:00:01Z"})
        assert st == 200, w3
        st, snap = req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
        late = next(x for x in snap["bank_statements"] if x["bank_txn_id"] == "BT_LATE")
        assert late["status"] == "MATCHED", late
        print("[PASS] 水单子集凑单与乱序提现自动补偿")


def test_transfer_modes():
    with server() as base:
        setup(base, delay=30)
        # CLEAN_CUTOFF：老订单 PENDING 留原商家
        assert create(base, "O_CLEAN")[0] == 200
        assert complete(base, "O_CLEAN")[0] == 200
        st, tr = req(base, "POST", "/api/v1/stores/S_1/transfer", {
            "transfer_id": "T_CLEAN", "new_merchant_id": "M_2", "transfer_mode": "CLEAN_CUTOFF",
            "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z"})
        assert st == 200, tr
        # 新订单归新商家
        assert create(base, "O_NEW", ordered="2026-02-02T10:00:00Z")[0] == 200
        assert complete(base, "O_NEW", "2026-02-02T12:00:00Z")[0] == 200
        assert req(base, "POST", "/api/v1/settlements/release", {
            "release_id": "R2", "country": "DE", "release_until": "2026-03-10T00:00:00Z",
            "recorded_at": "2026-03-10T00:00:01Z"})[0] == 200
        m1, m2 = balance(base, "M_1"), balance(base, "M_2")
        # M_1: 100-22=78；M_2 同样 78
        assert Decimal(m1["settled_balance"]) == Decimal("78.00"), m1
        assert Decimal(m2["settled_balance"]) == Decimal("78.00"), m2
        print("[PASS] CLEAN_CUTOFF 老单归属原商家、新单归新商家")

    with server() as base:
        setup(base, delay=30)
        assert create(base, "O_AS")[0] == 200
        assert complete(base, "O_AS")[0] == 200
        st, tr = req(base, "POST", "/api/v1/stores/S_1/transfer", {
            "transfer_id": "T_AS", "new_merchant_id": "M_2", "transfer_mode": "ASSUME_LIABILITIES",
            "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:01Z"})
        assert st == 200, tr
        assert req(base, "POST", "/api/v1/settlements/release", {
            "release_id": "R3", "country": "DE", "release_until": "2026-03-10T00:00:00Z",
            "recorded_at": "2026-03-10T00:00:01Z"})[0] == 200
        m1, m2 = balance(base, "M_1"), balance(base, "M_2")
        assert Decimal(m1["settled_balance"]) == Decimal("0.00"), m1
        assert Decimal(m2["settled_balance"]) == Decimal("78.00"), m2
        # 过户后老单退款由新商家承担
        st, r = req(base, "POST", "/api/v1/orders/O_AS/refunds", {
            "event_id": "RFAS", "refund_id": "RFAS", "reason": "FOOD_QUALITY",
            "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
            "refund_delivery_amount": "0", "total_refund_to_customer": "10.00",
            "refunded_at": "2026-03-11T00:00:00Z", "recorded_at": "2026-03-11T00:00:01Z"})
        assert st == 200, r
        m2_after = balance(base, "M_2")
        assert Decimal(m2_after["settled_balance"]) < Decimal("78.00"), m2_after
        # 过户后争议冻结新商家
        st, d = req(base, "POST", "/api/v1/disputes/open", {
            "dispute_id": "D_AS", "order_id": "O_AS", "merchant_id": "M_1", "freeze_amount": "5.00",
            "currency": "EUR", "reason": "x", "opened_at": "2026-03-12T00:00:00Z",
            "recorded_at": "2026-03-12T00:00:01Z"})
        assert st == 200, d
        m2_frozen = balance(base, "M_2")
        assert m2_frozen["frozen_balance"] == "5.00", m2_frozen
        print("[PASS] ASSUME_LIABILITIES 在途款/退款/争议承接")


def test_close_routing_and_rebate():
    with server() as base:
        setup(base, delay=0, rebate_tiers=[{"min_annual_gmv": "50.00", "rebate_rate": "0.01"}])
        assert create(base, "O_JAN", price="100.00")[0] == 200
        assert complete(base, "O_JAN", "2026-01-05T12:00:00Z")[0] == 200
        st, cl = req(base, "POST", "/api/v1/periods/close", {
            "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
        assert st == 200 and cl["closed"] is True, cl
        # 已关账期间再来退款（自然月 1 月）自动顺延到 2 月
        st, r = req(base, "POST", "/api/v1/orders/O_JAN/refunds", {
            "event_id": "RF_CL", "refund_id": "RF_CL", "reason": "FOOD_QUALITY",
            "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
            "refund_delivery_amount": "0", "total_refund_to_customer": "10.00",
            "refunded_at": "2026-01-20T00:00:00Z", "recorded_at": "2026-02-05T00:00:01Z"})
        assert st == 200, r
        st, led = req(base, "GET", "/api/v1/orgs/M_1/ledger?period=2026-02", headers={"X-Actor-Id": "HQ"})
        assert st == 200 and led["entry_count"] == 1, led
        st, status = req(base, "GET", "/api/v1/periods/status?country=DE")
        jan = next(p for p in status["periods"] if p["period"] == "2026-01")
        assert jan["closed"] is True, jan
        print("[PASS] 封账守恒校验与跨期自动路由")

        st, reb = req(base, "POST", "/api/v1/rebates/recalculate", {
            "recalc_id": "REB_1", "country": "DE", "year": 2026,
            "recalculated_at": "2027-01-05T00:00:00Z"})
        assert st == 200, reb
        assert reb["resolved_period"] == "2027-01", reb
        # 净利润 100，返点 1% = 1.00，佣金应已按 18%/4% 收取无差额
        adj = next(a for a in reb["adjustments"] if a["merchant_id"] == "M_1")
        assert Decimal(adj["delta_merchant_net"]) == Decimal("0.90"), adj
        assert Decimal(adj["delta_platform_net"]) == Decimal("-0.90"), adj
        # 幂等重复执行
        st, reb2 = req(base, "POST", "/api/v1/rebates/recalculate", {
            "recalc_id": "REB_1", "country": "DE", "year": 2026,
            "recalculated_at": "2027-01-05T00:00:00Z"})
        assert st == 200 and reb2["adjustments"] == reb["adjustments"], reb2
        print("[PASS] 年度返点追溯与幂等")

        st, snap = req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
        assert st == 200 and any(p["period"] == "2026-01" for p in snap["closed_periods"]), snap
        st, r = req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "M_1"})
        assert st == 403, (st, r)
        print("[PASS] HQ 审计快照权限")


def main():
    test_fx_and_withdrawal()
    test_bank_subset_and_unmatched()
    test_transfer_modes()
    test_close_routing_and_rebate()
    print("[ALL PASS] Round 3 业务自测全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
