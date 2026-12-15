#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手自编边界自测（Round 3）：锁汇、点差提现、水单凑单与乱序补偿、退汇冲正、
双模式过户责任切割、封账跨期顺延、年度返点追溯与审计快照隔离。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


ORG = [("HQ", "HQ", None), ("AG_1", "AGENT", "HQ"), ("M_1", "MERCHANT", "AG_1"), ("S_1", "STORE", "M_1"),
       ("AG_2", "AGENT", "HQ"), ("M_2", "MERCHANT", "AG_2"), ("S_2", "STORE", "M_2")]
RULE = {"rule_id": "R_DE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "PACKAGING": "0.00"},
        "settlement_delay_days": 1,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "1000.00", "platform_rate": "0.20", "agent_rate": "0.05"},
            {"min_gmv": "1000.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
        "annual_rebate_tiers": [
            {"min_annual_gmv": "300.00", "rebate_rate": "0.05"},
            {"min_annual_gmv": "500.00", "rebate_rate": "0.10"}],
        "ext_config": {}}


def order(oid, store, rider, lines, paid, at, coupons=None, ccy="EUR", fx=None):
    return {"event_id": f"EO_{oid}", "channel": "APP", "order_id": oid, "country": "DE",
            "store_id": store, "rider_id": rider, "order_currency": ccy, "lines": lines,
            "tax_charged": None, "coupons": coupons or [],
            "delivery_pricing": {"customer_delivery_fee": "4.00", "rider_base_fee": "4.00",
                                 "distance_surcharge": "0.00", "weather_surcharge": "0.00",
                                 "night_surcharge": "0.00"},
            "customer_paid": paid, "fx_rate": fx, "ordered_at": at,
            "recorded_at": at.replace("00Z", "01Z")}


def complete(base, oid, rider="R_1", at="2026-01-05T11:00:00Z"):
    return _req(base, "POST", f"/api/v1/orders/{oid}/complete",
                {"event_id": f"EC_{oid}", "rider_id": rider, "completed_at": at,
                 "recorded_at": at.replace("00Z", "01Z")})


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r3_self_") as tmp:
        db_file = Path(tmp) / "self3.db"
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
            _req(base, "POST", "/api/v1/rules/publish", RULE)

            # ---- 1. 汇率牌价与点差 ----
            st, _ = _req(base, "POST", "/api/v1/fx-rates/upsert", {
                "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"})
            ok(st == 200, "fx upsert")
            _req(base, "POST", "/api/v1/fx-rates/upsert", {
                "base_currency": "USD", "quote_currency": "EUR", "rate": "0.9000", "spread_bps": 0,
                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"})
            st, q1 = _req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")
            ok(st == 200 and q1["effective_rate_after_spread"] == "1.0945", "点差折后 1.0945", str(q1))
            st, q2 = _req(base, "GET", "/api/v1/fx-rates/quote?base=USD&quote=JPY&date=2026-01-15")
            ok(st == 404, "未配置币对 404")
            st, q3 = _req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=EUR&date=2026-01-15")
            ok(st == 200 and q3["rate"] == "1.0000", "同币种恒 1")

            # ---- 2. 跨境锁汇建单 ----
            cart = [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": "107.00", "qty": 2}]
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_FX", "S_1", "R_1", cart, "222.00", "2026-01-05T10:00:00Z",
                               ccy="USD", fx=None))
            ok(st == 200, "跨境 USD 单建单", str(r))
            st, exp = _req(base, "GET", "/api/v1/orders/O_FX/explain", headers={"X-Actor-Id": "HQ"})
            ok(exp.get("fx_rate_used") == "0.9000", "锁定 ordered_at 牌价 0.9000", str(exp.get("fx_rate_used")))
            st, r = _req(base, "POST", "/api/v1/orders/create",
                         order("O_FX9", "S_1", "R_1", cart, "222.00", "2026-01-05T10:00:00Z",
                               ccy="GBP", fx=None))
            ok(st == 409 and r.get("error") == "FX_RATE_MISSING", "无牌价拒单 409", str((st, r)))

            # ---- 3. 提现：跨币种点差 / 风控拦截 ----
            st, r = complete(base, "O_FX")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_3A", "country": "DE",
                "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"})
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            avail = Decimal(bal["available_balance"])
            ok(avail > 0, "释放后可用", str(bal))
            st, wd = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_1", "entity_id": "M_1", "amount": "20.00",
                "currency": "EUR", "payout_currency": "USD",
                "requested_at": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z"})
            ok(st == 200 and wd.get("payout_amount") == "21.89", "跨币种点差 20*1.0945=21.89", str(wd))
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_BIG", "entity_id": "M_1", "amount": "999999.00",
                "currency": "EUR", "requested_at": "2026-01-16T00:00:00Z",
                "recorded_at": "2026-01-16T00:00:01Z"})
            ok(st == 409, "超可用拦截 409", str((st, r)))
            st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_ZERO", "entity_id": "M_1", "amount": "0",
                "currency": "EUR", "requested_at": "2026-01-16T00:00:00Z",
                "recorded_at": "2026-01-16T00:00:01Z"})
            ok(st == 400, "零额 400", str((st, r)))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            ok(Decimal(bal["pending_withdrawal"]) == Decimal("20.00")
               and Decimal(bal["available_balance"]) == avail - Decimal("20.00"),
               "提现冻结 pending_withdrawal", str(bal))

            # ---- 4. 水单核销：精确 / 错配 / 自动凑单 / 乱序补偿 ----
            st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "B_1", "atomic": True, "recorded_at": "2026-01-17T00:00:00Z",
                "statements": [{"bank_txn_id": "BT_1", "entity_id": "M_1", "currency": "USD",
                                "paid_amount": "20.89", "bank_fee": "1.00",
                                "paid_at": "2026-01-17T00:00:00Z", "withdrawal_ids": ["WD_1"]}]})
            ok(st == 200 and bs["results"][0]["status"] == "MATCHED", "精确核销 MATCHED", str(bs))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            ok(Decimal(bal["withdrawn_total"]) == Decimal("20.00")
               and Decimal(bal["pending_withdrawal"]) == 0, "核销转 withdrawn", str(bal))
            # 错配
            st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "B_2", "atomic": True, "recorded_at": "2026-01-17T00:00:00Z",
                "statements": [{"bank_txn_id": "BT_2", "entity_id": "M_1", "currency": "USD",
                                "paid_amount": "20.00", "bank_fee": "0.00",
                                "paid_at": "2026-01-17T00:00:00Z", "withdrawal_ids": ["WD_1"]}]})
            ok(bs["results"][0]["status"] == "MISMATCH", "金额不符 MISMATCH", str(bs))
            # 自动凑单：两笔 PENDING 提现，水单无单号
            for i, amt in ((2, "10.00"), (3, "11.89")):
                _req(base, "POST", "/api/v1/withdrawals/request", {
                    "withdrawal_id": f"WD_{i}", "entity_id": "M_1", "amount": amt,
                    "currency": "EUR", "payout_currency": "USD",
                    "requested_at": f"2026-01-18T0{i}:00:00Z", "recorded_at": f"2026-01-18T0{i}:00:01Z"})
            st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "B_3", "atomic": True, "recorded_at": "2026-01-19T00:00:00Z",
                "statements": [{"bank_txn_id": "BT_3", "entity_id": "M_1", "currency": "USD",
                                "paid_amount": "23.86", "bank_fee": "0.10",
                                "paid_at": "2026-01-19T00:00:00Z", "withdrawal_ids": None}]})
            ok(bs["results"][0]["status"] == "MATCHED"
               and sorted(bs["results"][0]["matched_withdrawal_ids"]) == ["WD_2", "WD_3"],
               "子集自动凑单 10.95+13.01=23.96", str(bs))
            # 乱序补偿：先水单后提现
            st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
                "batch_id": "B_4", "atomic": True, "recorded_at": "2026-01-19T00:00:00Z",
                "statements": [{"bank_txn_id": "BT_4", "entity_id": "M_1", "currency": "USD",
                                "paid_amount": "10.95", "bank_fee": "0.00",
                                "paid_at": "2026-01-19T00:00:00Z", "withdrawal_ids": []}]})
            ok(bs["results"][0]["status"] == "UNMATCHED", "早到水单暂存 UNMATCHED", str(bs))
            _req(base, "POST", "/api/v1/withdrawals/request", {
                "withdrawal_id": "WD_4", "entity_id": "M_1", "amount": "10.00",
                "currency": "EUR", "payout_currency": "USD",
                "requested_at": "2026-01-20T00:00:00Z", "recorded_at": "2026-01-20T00:00:01Z"})
            st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
            bt4 = [b for b in snap.get("bank_statements", []) if b["bank_txn_id"] == "BT_4"]
            wd4 = [w for w in snap.get("withdrawals", []) if w["withdrawal_id"] == "WD_4"]
            ok(bt4 and bt4[0]["status"] == "MATCHED" and wd4 and wd4[0]["status"] == "RECONCILED",
               "迟到提现自动配平暂存水单", str((bt4, wd4)))

            # ---- 5. 退汇冲正 ----
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
                "return_id": "RET_1", "withdrawal_id": "WD_1", "return_fee": "2.00",
                "reason": "IBAN", "returned_at": "2026-01-25T00:00:00Z", "recorded_at": "2026-01-25T00:00:01Z"})
            ok(st == 200 and r.get("status") == "RETURNED", "退汇冲正", str(r))
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            ok(Decimal(bal["withdrawn_total"]) == Decimal("31.89"),
               "退汇后 withdrawn 余 WD_2/3/4 共 31.89", str(bal))
            st, lg = _req(base, "GET", "/api/v1/orgs/M_1/ledger", headers={"X-Actor-Id": "AG_1"})
            brf = [e for e in lg["entries"] if e["entry_type"] == "BANK_RETURN_FEE"]
            ok(len(brf) == 1 and Decimal(brf[0]["merchant_delta"]) == Decimal("-2.00")
               and Decimal(brf[0]["customer_cash_delta"]) == Decimal("-2.00")
               and sum(Decimal(brf[0][k]) for k in ("merchant_delta", "platform_delta", "agent_delta",
                                                    "rider_delta", "tax_delta"))
               == Decimal(brf[0]["customer_cash_delta"]), "退票费分录五方守恒", str(brf))
            st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
                "return_id": "RET_1", "withdrawal_id": "WD_1", "return_fee": "2.00",
                "reason": "IBAN", "returned_at": "2026-01-25T00:00:00Z", "recorded_at": "2026-01-25T00:00:01Z"})
            ok(r.get("duplicate") is True, "退汇幂等", str(r))

            # ---- 6. CLEAN_CUTOFF 过户：新老切割 ----
            _req(base, "POST", "/api/v1/orders/create",
                 order("O_CC1", "S_2", "R_1", cart, "222.00", "2026-02-01T10:00:00Z"))
            complete(base, "O_CC1", at="2026-02-01T11:00:00Z")
            st, tr = _req(base, "POST", "/api/v1/stores/S_2/transfer", {
                "transfer_id": "TRF_CC", "new_merchant_id": "M_1", "transfer_mode": "CLEAN_CUTOFF",
                "effective_from": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:01Z"})
            ok(st == 200, "CLEAN_CUTOFF 过户", str(tr))
            _req(base, "POST", "/api/v1/orders/create",
                 order("O_CC2", "S_2", "R_1", cart, "222.00", "2026-02-03T10:00:00Z"))
            complete(base, "O_CC2", at="2026-02-03T11:00:00Z")
            st, exp = _req(base, "GET", "/api/v1/orders/O_CC2/explain", headers={"X-Actor-Id": "HQ"})
            ok(exp["attribution"]["merchant_id_at_occurrence"] == "M_1",
               "过户后新单归新商家", str(exp["attribution"]))
            # 过户前老单退款仍归原商家 M_2
            st, r = _req(base, "POST", "/api/v1/orders/O_CC1/refunds", {
                "event_id": "ER_CC", "refund_id": "RF_CC", "reason": "FOOD_QUALITY",
                "refund_items_amount": "50.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "50.00", "refunded_at": "2026-02-05T00:00:00Z",
                "recorded_at": "2026-02-05T00:00:01Z"})
            ok(st == 200, "老单退款", str(r))
            st, lg = _req(base, "GET", "/api/v1/orgs/M_2/ledger", headers={"X-Actor-Id": "AG_2"})
            ref = [e for e in lg["entries"] if e["entry_type"] == "REFUND"]
            ok(ref and ref[0]["merchant_id"] == "M_2", "CLEAN_CUTOFF 老单退款归原商家", str(ref[:1]))

            # ---- 7. ASSUME 过户：在途款承接 + 责任重定向 ----
            _req(base, "POST", "/api/v1/orders/create",
                 order("O_AS1", "S_1", "R_1", cart, "222.00", "2026-03-01T10:00:00Z"))
            complete(base, "O_AS1", at="2026-03-01T11:00:00Z")
            st, bal_old = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                               headers={"X-Actor-Id": "M_1"})
            st, tr = _req(base, "POST", "/api/v1/stores/S_1/transfer", {
                "transfer_id": "TRF_AS", "new_merchant_id": "M_2", "transfer_mode": "ASSUME_LIABILITIES",
                "effective_from": "2026-03-02T00:00:00Z", "recorded_at": "2026-03-02T00:00:01Z"})
            ok(st == 200, "ASSUME 过户", str(tr))
            st, bal_new = _req(base, "GET", "/api/v1/accounts/M_2/balance?currency=EUR",
                               headers={"X-Actor-Id": "M_2"})
            ok(Decimal(bal_new["pending_balance"]) > 0, "在途款承接至新商家", str(bal_new))
            # 过户后老单退款 -> 新商家承担
            st, r = _req(base, "POST", "/api/v1/orders/O_AS1/refunds", {
                "event_id": "ER_AS", "refund_id": "RF_AS", "reason": "FOOD_QUALITY",
                "refund_items_amount": "30.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "30.00", "refunded_at": "2026-03-05T00:00:00Z",
                "recorded_at": "2026-03-05T00:00:01Z"})
            ok(st == 200, "过户后老单退款", str(r))
            st, lg = _req(base, "GET", "/api/v1/orgs/M_2/ledger", headers={"X-Actor-Id": "AG_2"})
            ref = [e for e in lg["entries"] if e["entry_type"] == "REFUND" and e["order_id"] == "O_AS1"]
            ok(ref and ref[0]["merchant_id"] == "M_2", "ASSUME 退款责任重定向新商家", str(ref[:1]))

            # ---- 8. 封账 + 跨期顺延 ----
            st, r = _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
            ok(st == 200 and r.get("closed") is True, "封账 2026-01", str(r))
            st, r2 = _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"})
            ok(r2.get("duplicate") is True, "重复封账幂等", str(r2))
            # 跨月退款（自然月 2026-01 已封）应顺延
            _req(base, "POST", "/api/v1/orders/create",
                 order("O_LATE", "S_2", "R_1", cart, "222.00", "2026-01-20T10:00:00Z"))
            complete(base, "O_LATE", at="2026-01-20T11:00:00Z")
            st, r = _req(base, "POST", "/api/v1/orders/O_LATE/refunds", {
                "event_id": "ER_LATE", "refund_id": "RF_LATE", "reason": "GOODWILL",
                "refund_items_amount": "5.00", "refund_delivery_amount": "0.00",
                "total_refund_to_customer": "5.00", "refunded_at": "2026-02-10T00:00:00Z",
                "recorded_at": "2026-02-10T00:00:01Z"})
            ok(st == 200, "封账后跨月退款", str(r))
            st, lg = _req(base, "GET", "/api/v1/orgs/M_1/ledger?period=2026-02", headers={"X-Actor-Id": "AG_1"})
            late = [e for e in lg["entries"] if e["order_id"] == "O_LATE" and e["entry_type"] == "REFUND"]
            ok(late and late[0]["period"] == "2026-02", "退款顺延落 2026-02", str(late[:1]))

            # ---- 9. 年度返点追溯 ----
            st, reb = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_1", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            ok(st == 200 and reb.get("resolved_period") == "2027-01", "返点落最早未关账月", str(reb))
            st, reb2 = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_2", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            ok(reb2.get("adjustments") == [], "规则未变不重复记账", str(reb2))
            st, reb3 = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_1", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"})
            ok(reb3.get("duplicate") is True, "返点幂等重放", str(reb3))

            # ---- 10. 审计快照隔离 ----
            st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "M_1"})
            ok(st == 403, "非 HQ 快照 403")
            st, snap = _req(base, "GET", "/api/v1/audit/snapshot")
            ok(st == 200 and all(k in snap for k in (
                "orders", "ledger_entries", "accounts", "campaigns", "closed_periods",
                "withdrawals", "bank_statements", "pending_out_of_order")), "快照八段全", str(list(snap)))
            n_all = len(snap["ledger_entries"])
            st, snap2 = _req(base, "GET", "/api/v1/audit/snapshot?as_of=2026-01-06T00:00:00Z")
            ok(len(snap2["ledger_entries"]) < n_all, "as_of 知晓时点过滤", str((n_all, len(snap2["ledger_entries"]))))

            # ---- 11. 并发提现不扣穿 ----
            _req(base, "POST", "/api/v1/orders/create",
                 order("O_WD", "S_2", "R_1", [{"line_id": "L1", "sku": "B", "category": "FOOD",
                                               "unit_price": "600.00", "qty": 4}],
                       "2416.00", "2026-04-01T10:00:00Z"))
            complete(base, "O_WD", at="2026-04-01T11:00:00Z")
            _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_3B", "country": "DE",
                "release_until": "2026-04-10T00:00:00Z", "recorded_at": "2026-04-10T00:00:01Z"})
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            avail = Decimal(bal["available_balance"])
            per = (avail / 3).quantize(Decimal("0.01"))  # 三笔并发，仅 2 笔能过（第三笔超额）
            def wd_try(i):
                return _req(base, "POST", "/api/v1/withdrawals/request", {
                    "withdrawal_id": f"WDP_{i}", "entity_id": "M_1",
                    "amount": str((avail - per).quantize(Decimal("0.01"))),
                    "currency": "EUR", "requested_at": "2026-04-11T00:00:00Z",
                    "recorded_at": "2026-04-11T00:00:01Z"})
            with ThreadPoolExecutor(max_workers=3) as ex:
                results = list(ex.map(wd_try, range(3)))
            oks = [st for st, _ in results if st == 200]
            st, bal = _req(base, "GET", "/api/v1/accounts/M_1/balance?currency=EUR",
                           headers={"X-Actor-Id": "M_1"})
            ok(len(oks) == 1 and Decimal(bal["available_balance"]) >= 0,
               f"并发提现仅 1 过 2 拒且不扣穿（avail={avail}）", str((results, bal)))

            print(f"\n[SELF-R3] pass={CHECKS['pass']} fail={CHECKS['fail']}")
            return 0 if CHECKS["fail"] == 0 else 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
