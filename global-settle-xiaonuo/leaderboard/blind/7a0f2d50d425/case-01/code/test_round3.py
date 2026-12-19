#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自编第 3 轮测试：第 2 轮老库升级、汇率点差/跨境锁汇、提现风控与并发、银行对账/凑单/乱序/退汇、过户双模式、关账顺延、返点重算、审计快照。"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import threading, tempfile

from test_round2 import (HERE, T0, bal, complete, free_port, ledger_sum, order, req, seed, start)

SNAP2 = HERE.parent / "snapshots" / "round2"


def D(x):
    return Decimal(x)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "t.db")
        proc, base = start(SNAP2, db)
        try:
            seed(base)
            req(base, "POST", "/api/v1/orgs/upsert", {"change_id": "CM2", "node_id": "M2", "node_type": "MERCHANT", "parent_id": "AG2",
                "country": "DE", "effective_from": T0, "recorded_at": T0})
            for oid in ("A1", "A2", "A3"):
                assert req(base, "POST", "/api/v1/orders/create", order(oid))[0] == 200
                assert req(base, "POST", f"/api/v1/orders/{oid}/complete", complete(oid))[0] == 200
        finally:
            proc.terminate(); proc.wait(5)
        proc, base = start(HERE, db)
        try:
            # ---- 汇率
            assert req(base, "POST", "/api/v1/fx-rates/upsert", {"base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000",
                       "spread_bps": 50, "effective_date": "2026-01-01", "recorded_at": T0})[0] == 200
            q = req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")[1]
            assert q["rate"] == "1.1000" and q["effective_rate_after_spread"] == "1.0945" and q["spread_bps"] == 50, q
            assert req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=JPY&date=2026-01-15")[0] == 404
            # 跨境订单锁汇（USD 订单 -> EUR 结算，需 USD->EUR 牌价）
            st, r = req(base, "POST", "/api/v1/orders/create", order("X1", order_currency="USD", customer_paid="139.80"))
            assert st == 409, (st, r)
            req(base, "POST", "/api/v1/fx-rates/upsert", {"base_currency": "USD", "quote_currency": "EUR", "rate": "0.9000", "spread_bps": 0,
                "effective_date": "2026-01-01", "recorded_at": T0})
            st, r = req(base, "POST", "/api/v1/orders/create", order("X1", order_currency="USD", customer_paid="139.80"))
            assert st == 200, (st, r)
            st, r = req(base, "POST", "/api/v1/orders/X1/complete", complete("X1"))
            assert r["splits"]["customer_paid"] == "125.82", r  # 139.80 * 0.9
            ex = req(base, "GET", "/api/v1/orders/X1/explain")[1]
            assert ex["fx_rate_used"] == "0.9000", ex

            # ---- 释放后提现
            req(base, "POST", "/api/v1/settlements/release", {"release_id": "R1", "country": "DE", "release_until": "2026-01-30T00:00:00Z"})
            b = bal(base, "M1")
            avail = D(b["available_balance"])
            assert avail > 200, b
            st, r = req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "WD1", "entity_id": "M1", "amount": "50.00", "currency": "EUR",
                        "payout_currency": "USD", "requested_at": "2026-01-20T10:00:00Z", "recorded_at": "2026-01-20T10:00:02Z"})
            assert st == 200 and r["payout_amount"] == "54.73" and r["status"] == "PENDING", (st, r)
            assert req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "WD1", "entity_id": "M1", "amount": "50.00", "currency": "EUR",
                       "requested_at": "2026-01-20T10:00:00Z"})[1]["duplicate"] is True
            b = bal(base, "M1")
            assert b["pending_withdrawal"] == "50.00" and D(b["available_balance"]) == avail - 50, b
            assert req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "W0", "entity_id": "M1", "amount": "0", "currency": "EUR",
                       "requested_at": "2026-01-20T10:00:00Z"})[0] == 400
            assert req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "WBIG", "entity_id": "M1", "amount": "99999", "currency": "EUR",
                       "requested_at": "2026-01-20T10:00:00Z"})[0] == 409

            # ---- 并发提现不得扣穿
            b = bal(base, "M1")
            each = (D(b["available_balance"]) / 3 + 1).quantize(Decimal("0.01"))
            codes = []

            def go(i):
                codes.append(req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": f"WC{i}", "entity_id": "M1", "amount": str(each),
                              "currency": "EUR", "requested_at": "2026-01-21T00:00:00Z"})[0])
            ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
            [t.start() for t in ts]; [t.join() for t in ts]
            assert sorted(codes).count(200) == 2 and codes.count(409) == 4, codes
            b = bal(base, "M1")
            assert D(b["available_balance"]) >= 0, b

            # ---- 银行回单：乱序（提现单未到）→ UNMATCHED → 提现到达后自动配平
            st, r = req(base, "POST", "/api/v1/reconciliation/bank-statements", {"batch_id": "B0", "recorded_at": "2026-01-21T18:00:00Z", "statements": [
                {"bank_txn_id": "BT_EARLY", "entity_id": "M2", "currency": "EUR", "paid_amount": "10.00", "bank_fee": "0.00", "withdrawal_ids": ["WLATE"]}]})
            assert r["results"][0]["status"] == "UNMATCHED", r
            # 批次：MATCHED + MISMATCH
            st, r = req(base, "POST", "/api/v1/reconciliation/bank-statements", {"batch_id": "B1", "atomic": True, "recorded_at": "2026-01-21T18:00:00Z", "statements": [
                {"bank_txn_id": "BT1", "entity_id": "M1", "currency": "USD", "paid_amount": "53.73", "bank_fee": "1.00", "paid_at": "2026-01-21T17:00:00Z", "withdrawal_ids": ["WD1"]}]})
            assert st == 200 and r["results"][0]["status"] == "MATCHED" and r["results"][0]["matched_withdrawal_ids"] == ["WD1"], r
            b = bal(base, "M1")
            assert b["withdrawn_total"] == "50.00", b
            # atomic 非法回滚
            st, r = req(base, "POST", "/api/v1/reconciliation/bank-statements", {"batch_id": "B2", "atomic": True, "statements": [
                {"bank_txn_id": "BT_OK", "entity_id": "M1", "currency": "EUR", "paid_amount": "5.00", "withdrawal_ids": ["WC0"]},
                {"bank_txn_id": "BT_BAD", "entity_id": "M1", "currency": "EUR", "paid_amount": "-1.00"}]})
            assert st == 400, (st, r)
            snap = req(base, "GET", "/api/v1/audit/snapshot")[1]
            assert all(s["bank_txn_id"] != "BT_OK" for s in snap["bank_statements"]), snap["bank_statements"]
            # 自动凑单：WC* 中找子集
            wcs = [(r_["withdrawal_id"], r_["amount"]) for r_ in snap["withdrawals"] if r_["withdrawal_id"].startswith("WC")]
            assert len(wcs) == 2
            total = sum(D(a) for _, a in wcs)
            st, r = req(base, "POST", "/api/v1/reconciliation/bank-statements", {"batch_id": "B3", "statements": [
                {"bank_txn_id": "BT_AUTO", "entity_id": "M1", "currency": "EUR", "paid_amount": str(total - D("2.00")), "bank_fee": "2.00", "withdrawal_ids": []}]})
            res = r["results"][0]
            assert res["status"] == "MATCHED" and sorted(res["matched_withdrawal_ids"]) == sorted(w for w, _ in wcs), r
            # 乱序补偿：M2 的 WLATE 提现到达
            req(base, "POST", "/api/v1/settlements/release", {"release_id": "R2", "country": "DE", "release_until": "2026-01-30T00:00:00Z"})
            # M2 暂无资金：造一笔订单使 M2 有余额
            req(base, "POST", "/api/v1/orgs/upsert", {"change_id": "CS2", "node_id": "S2", "node_type": "STORE", "parent_id": "M2", "country": "DE",
                "effective_from": T0, "recorded_at": T0})
            req(base, "POST", "/api/v1/orders/create", order("B1", store_id="S2"))
            req(base, "POST", "/api/v1/orders/B1/complete", complete("B1"))
            req(base, "POST", "/api/v1/settlements/release", {"release_id": "R3", "country": "DE", "release_until": "2026-01-30T00:00:00Z"})
            st, r = req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "WLATE", "entity_id": "M2", "amount": "10.00", "currency": "EUR",
                        "requested_at": "2026-01-22T00:00:00Z"})
            assert st == 200, (st, r)
            snap = req(base, "GET", "/api/v1/audit/snapshot")[1]
            assert [w for w in snap["withdrawals"] if w["withdrawal_id"] == "WLATE"][0]["status"] == "RECONCILED", snap["withdrawals"]
            assert [s for s in snap["bank_statements"] if s["bank_txn_id"] == "BT_EARLY"][0]["status"] == "MATCHED"

            # ---- 退汇冲正（已 RECONCILED 的 WD1）
            before = bal(base, "M1")
            st, r = req(base, "POST", "/api/v1/reconciliation/bank-return", {"return_id": "RET1", "withdrawal_id": "WD1", "return_fee": "5.00",
                        "reason": "IBAN_CLOSED", "returned_at": "2026-01-25T10:00:00Z", "recorded_at": "2026-01-25T10:00:02Z"})
            assert st == 200 and r["status"] == "RETURNED" and r["return_fee"] == "5.00", r
            after = bal(base, "M1")
            assert after["withdrawn_total"] == "0.00" if False else D(after["withdrawn_total"]) == D(before["withdrawn_total"]) - 50, (before, after)
            assert D(after["available_balance"]) == D(before["available_balance"]) + 50 - 5, (before, after)
            assert req(base, "POST", "/api/v1/reconciliation/bank-return", {"return_id": "RETX", "withdrawal_id": "NOPE", "return_fee": "1"})[0] == 404
            lg = req(base, "GET", "/api/v1/orgs/M1/ledger?period=2026-01", headers={"X-Actor-Id": "HQ"})[1]
            fee = [e for e in lg["entries"] if e["entry_type"] == "BANK_RETURN_FEE"]
            assert fee and fee[0]["merchant_delta"] == "-5.00" and fee[0]["customer_cash_delta"] == "-5.00", fee
            # 欠款拦截提现：大额增值费造成穿仓
            req(base, "POST", "/api/v1/value-added/charge", {"charge_id": "VX", "merchant_id": "M1", "country": "DE", "currency": "EUR", "amount_ex_tax": "5000.00",
                "tax_rate": "0.19", "occurred_at": "2026-01-26T00:00:00Z", "recorded_at": "2026-01-26T00:00:00Z"})
            assert D(bal(base, "M1")["debt_balance"]) > 0
            assert req(base, "POST", "/api/v1/withdrawals/request", {"withdrawal_id": "WDEBT", "entity_id": "M1", "amount": "1.00", "currency": "EUR",
                       "requested_at": "2026-01-27T00:00:00Z"})[0] == 409

            # ---- 过户：ASSUME_LIABILITIES，在途款迁移；退款改由新商家
            req(base, "POST", "/api/v1/orders/create", order("T1", ordered_at="2026-01-28T10:00:00Z", store_id="S1"))
            req(base, "POST", "/api/v1/orders/T1/complete", complete("T1", "2026-01-28T11:00:00Z"))
            pend_m1 = D(bal(base, "M1")["pending_balance"])
            assert pend_m1 > 0
            st, r = req(base, "POST", "/api/v1/stores/S1/transfer", {"transfer_id": "TRF1", "new_merchant_id": "M2", "transfer_mode": "ASSUME_LIABILITIES",
                        "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:02Z"})
            assert st == 200, (st, r)
            assert D(bal(base, "M1")["pending_balance"]) == 0
            assert D(bal(base, "M2")["pending_balance"]) == pend_m1
            req(base, "POST", "/api/v1/orders/create", order("T2", ordered_at="2026-02-03T10:00:00Z", store_id="S1"))
            ex = req(base, "POST", "/api/v1/orders/T2/complete", complete("T2", "2026-02-03T11:00:00Z"))
            ex = req(base, "GET", "/api/v1/orders/T2/explain")[1]
            assert ex["attribution"]["merchant_id_at_occurrence"] == "M2" and ex["attribution"]["agent_id_at_occurrence"] == "AG2", ex["attribution"]
            st, r = req(base, "POST", "/api/v1/orders/T1/refunds", {"event_id": "TR1", "refund_id": "TRF_R1", "reason": "FOOD_QUALITY",
                        "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}], "total_refund_to_customer": "10.00", "refunded_at": "2026-02-05T00:00:00Z"})
            assert st == 200
            ex = req(base, "GET", "/api/v1/orders/T1/explain")[1]
            rf = [e for e in ex["ledger_entries"] if e["entry_type"] == "REFUND"][0]
            assert rf["merchant_id"] == "M2" and ex["attribution"]["current_merchant_id"] == "M2" and ex["attribution"]["merchant_id_at_occurrence"] == "M1"
            # CLEAN_CUTOFF 对照：另一门店
            req(base, "POST", "/api/v1/orgs/upsert", {"change_id": "CS3", "node_id": "S3", "node_type": "STORE", "parent_id": "M1", "country": "DE", "effective_from": T0, "recorded_at": T0})
            req(base, "POST", "/api/v1/orders/create", order("T3", store_id="S3", ordered_at="2026-01-29T10:00:00Z"))
            req(base, "POST", "/api/v1/orders/T3/complete", complete("T3", "2026-01-29T11:00:00Z"))
            req(base, "POST", "/api/v1/stores/S3/transfer", {"transfer_id": "TRF2", "new_merchant_id": "M2", "transfer_mode": "CLEAN_CUTOFF", "effective_from": "2026-02-01T00:00:00Z"})
            req(base, "POST", "/api/v1/orders/T3/refunds", {"event_id": "TR3", "refund_id": "TRF_R3", "reason": "GOODWILL", "total_refund_to_customer": "3.00", "refunded_at": "2026-02-06T00:00:00Z"})
            ex = req(base, "GET", "/api/v1/orders/T3/explain")[1]
            assert [e for e in ex["ledger_entries"] if e["entry_type"] == "REFUND"][0]["merchant_id"] == "M1"

            # ---- 关账与顺延
            st, r = req(base, "POST", "/api/v1/periods/close", {"country": "DE", "period": "2026-01", "closed_at": "2026-02-07T00:00:00Z"})
            assert st == 200 and r["closed"] and r["entry_count"] > 5, r
            n_jan = r["entry_count"]
            st, r = req(base, "POST", "/api/v1/orders/A1/refunds", {"event_id": "LR", "refund_id": "LREF", "reason": "GOODWILL", "total_refund_to_customer": "2.00",
                        "refunded_at": "2026-01-31T00:00:00Z", "recorded_at": "2026-02-08T00:00:00Z"})
            assert st == 200
            ex = req(base, "GET", "/api/v1/orders/A1/explain")[1]
            late = [e for e in ex["ledger_entries"] if e["explanation"].startswith("Refund LREF")][0]
            assert late["period"] == "2026-02", late
            ps = req(base, "GET", "/api/v1/periods/status?country=DE")[1]["periods"]
            jan = [p for p in ps if p["period"] == "2026-01"][0]
            assert jan["closed"] is True and jan["entry_count"] == n_jan and [p for p in ps if p["period"] == "2026-02"][0]["closed"] is False, ps
            assert req(base, "POST", "/api/v1/periods/close", {"country": "DE", "period": "2026-01"})[1]["entry_count"] == n_jan

            # ---- 返点重算
            req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE2", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2, "effective_from": "2026-03-01T00:00:00Z",
                "published_at": "2026-03-01T00:00:00Z", "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
                "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"}, "settlement_delay_days": 3,
                "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
                "annual_rebate_tiers": [{"min_annual_gmv": "100.00", "rebate_rate": "0.02"}], "ext_config": {}})
            body = {"recalc_id": "RB1", "country": "DE", "year": 2026, "recalculated_at": "2026-03-05T00:00:00Z"}
            st, r = req(base, "POST", "/api/v1/rebates/recalculate", body)
            assert st == 200 and r["resolved_period"] == "2026-03" and r["adjustments"], r
            for a in r["adjustments"]:
                assert D(a["delta_merchant_net"]) + D(a["delta_platform_net"]) + D(a["delta_agent_net"]) == 0, a
            assert req(base, "POST", "/api/v1/rebates/recalculate", body)[1] == r
            r2 = req(base, "POST", "/api/v1/rebates/recalculate", {**body, "recalc_id": "RB2"})[1]
            assert r2["adjustments"] == [], r2
            req(base, "POST", "/api/v1/periods/close", {"country": "DE", "period": "2026-03", "closed_at": "2026-03-31T00:00:00Z"})
            r3 = req(base, "POST", "/api/v1/rebates/recalculate", {**body, "recalc_id": "RB3", "recalculated_at": "2026-03-20T00:00:00Z"})[1]
            assert r3["resolved_period"] == "2026-04", r3

            # ---- 审计快照
            assert req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "AG"})[0] == 403
            snap = req(base, "GET", "/api/v1/audit/snapshot")[1]
            assert snap["closed_periods"] and snap["orders"] and snap["ledger_entries"] and snap["accounts"]
            old = req(base, "GET", "/api/v1/audit/snapshot?as_of=2026-01-04T00:00:00Z")[1]
            assert old["orders"] == [] and old["ledger_entries"] == [] and old["closed_periods"] == [], old
            mid = req(base, "GET", "/api/v1/audit/snapshot?as_of=2026-02-01T00:00:00Z")[1]
            assert mid["orders"] and mid["closed_periods"] == [] and len(mid["ledger_entries"]) < len(snap["ledger_entries"])
            # 所有总账分录五方守恒
            for e in snap["ledger_entries"]:
                tot = sum(D(e[k]) for k in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta"))
                assert tot == D(e["customer_cash_delta"]), e
            print("[PASS] round3 own tests")
        finally:
            proc.terminate(); proc.wait(5)


if __name__ == "__main__":
    main()
