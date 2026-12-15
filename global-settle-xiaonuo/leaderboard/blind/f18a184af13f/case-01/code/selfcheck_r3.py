#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第 3 轮业务深度自测（汇率 / 并购过户 / 提现对账 / 关账路由 / 返点重算 / 审计）。

与 ``selfcheck.py`` 共用测试脚手架。用法：python selfcheck_r3.py
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import selfcheck as sc  # noqa: E402
from selfcheck import check, eq, d, _req, _free_port  # noqa: E402


def seed_r3(base):
    for nid, ntype, pid in [
        ("HQ", "HQ", None),
        ("AG_DE", "AGENT", "HQ"),
        ("M_DE", "MERCHANT", "AG_DE"),
        ("S_DE", "STORE", "M_DE"),
        ("M_DE2", "MERCHANT", "AG_DE"),
        ("S_DE2", "STORE", "M_DE2"),
    ]:
        st, _ = _req(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z",
            "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
        })
        assert st == 200, (nid, st)
    st, _ = _req(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R_1", "agent_id": "AG_DE", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z",
    })
    assert st == 200
    for rule in (
        {"rule_id": "RULE_DE_2026_V1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
         "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
         "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
         "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19"},
         "settlement_delay_days": 3,
         "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
         "annual_rebate_tiers": [{"min_annual_gmv": "1000.00", "rebate_rate": "0.01"}],
         "ext_config": {}},
        # 以美元结算的国家（跨境订单场景）
        {"rule_id": "RULE_US_2026_V1", "country": "US", "settlement_currency": "USD", "currency_decimals": 2,
         "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
         "tax_mode": "INCLUSIVE", "default_tax_rate": "0.10", "category_tax_rates": {},
         "settlement_delay_days": 1,
         "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.02"}],
         "annual_rebate_tiers": [], "ext_config": {}},
    ):
        st, _ = _req(base, "POST", "/api/v1/rules/publish", rule)
        assert st == 200, (rule["rule_id"], st)


def de_order(order_id, customer_paid="125.90", store="S_DE", lines=None, coupons=None):
    return {
        "event_id": f"EVT_{order_id}", "channel": "APP", "order_id": order_id, "country": "DE",
        "store_id": store, "rider_id": "R_1", "order_currency": "EUR",
        "lines": lines or [
            {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
            {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
        ],
        "tax_charged": None, "coupons": coupons or [],
        "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
                             "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": customer_paid, "fx_rate": None,
        "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:00:02Z",
    }


# ------------------------------------------------------------ 汇率牌价 --------
def test_fx(base):
    print("\n[组 R3-1] 牌价维护、折后报价与跨境订单锁汇")
    st, r = _req(base, "POST", "/api/v1/fx-rates/upsert", {
        "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
        "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z",
    })
    eq("牌价维护 200", st, 200)
    st, q = _req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-01-15")
    eq("牌价查询 200", st, 200)
    eq("命中牌价", q.get("effective_date"), "2026-01-01")
    eq("折后汇率 = rate * (1 - spread/10000)", d(q.get("effective_rate_after_spread")), Decimal("1.0945"))
    st, r = _req(base, "GET", "/api/v1/fx-rates/quote?base=EUR&quote=JPY&date=2026-01-15")
    eq("未配置牌价 404", st, 404)

    # 跨境订单：未给汇率时自动锁定下单日牌价
    us_store = "S_US"
    _req(base, "POST", "/api/v1/orgs/upsert", {
        "change_id": "CHG_S_US", "node_id": us_store, "node_type": "STORE", "parent_id": "M_DE",
        "country": "US", "effective_from": "2026-01-01T00:00:00Z",
        "recorded_at": "2026-01-01T00:00:00Z", "metadata": {},
    })
    order = de_order("ORD_US_1", customer_paid="100.00", store=us_store)
    order["country"] = "US"
    order["order_currency"] = "EUR"
    order["lines"] = [{"line_id": "L1", "sku": "X", "category": "FOOD", "unit_price": "100.00", "qty": 1}]
    order["delivery_pricing"] = {"customer_delivery_fee": "0.00", "rider_base_fee": "0.00",
                                 "distance_surcharge": "0.00", "weather_surcharge": "0.00", "night_surcharge": "0.00"}
    st, r = _req(base, "POST", "/api/v1/orders/create", order)
    eq("跨境订单下单 200", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_US_1/complete", {
        "event_id": "EVT_CMP_US", "rider_id": "R_1",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    eq("跨境订单完单 200", st, 200)
    sp = r.get("splits", {})
    eq("结算币种为美元", r.get("settlement_currency"), "USD")
    eq("按牌价折算后的顾客实付", sp.get("customer_paid"), "110.00")
    total = sum(d(sp[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    eq("跨境订单五方守恒", total, d(sp["customer_paid"]))
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_US_1/explain", headers={"X-Actor-Id": "HQ"})
    eq("锁定汇率回显", ex.get("fx_rate_used"), "1.1000")


# ---------------------------------------------------------- 提现与对账 --------
def test_withdrawals(base):
    print("\n[组 R3-2] 提现风控、并发防扣穿、跨境点差与银行回单对账")
    # 先产生可提现余额
    for index in range(3):
        oid = f"ORD_WD_{index}"
        _req(base, "POST", "/api/v1/orders/create", de_order(oid))
        _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
            "event_id": f"EVT_CMP_{oid}", "rider_id": "R_1",
            "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
        })
    st, _ = _req(base, "POST", "/api/v1/settlements/release", {
        "release_id": "REL_R3_1", "country": "DE",
        "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z",
    })
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    available = d(bal["available_balance"])
    check("商家有可提现余额", available > 0, str(bal))

    # 超额提现拦截
    st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_OVER", "entity_id": "M_DE", "amount": "99999.00", "currency": "EUR",
        "requested_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:00Z",
    })
    eq("超额提现拦截 409", st, 409)
    # 非正金额
    st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_ZERO", "entity_id": "M_DE", "amount": "0.00", "currency": "EUR",
        "requested_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:00Z",
    })
    eq("零金额提现 400", st, 400)

    # 跨境提现：按点差折算打款金额
    st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_FX", "entity_id": "M_DE", "amount": "20.00", "currency": "EUR",
        "payout_currency": "USD", "requested_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:00Z",
    })
    eq("跨境提现 200", st, 200)
    eq("提现状态", r.get("status"), "PENDING")
    eq("打款金额含点差折算", d(r.get("payout_amount")), d("20.00") * d("1.0945"))

    # 同币种提现不扣点差
    st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_SAME", "entity_id": "M_DE", "amount": "10.00", "currency": "EUR",
        "requested_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:00Z",
    })
    eq("同币种提现打款额=本金", d(r.get("payout_amount")), d("10.00"))

    # 银行回单：指定提现单号且金额相等 -> MATCHED
    payout = d(r.get("payout_amount"))
    st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_1", "atomic": True, "recorded_at": "2026-02-03T00:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_R3_1", "entity_id": "M_DE", "currency": "EUR",
            "paid_amount": str(payout - d("1.00")), "bank_fee": "1.00",
            "paid_at": "2026-02-03T00:00:00Z", "withdrawal_ids": ["WD_SAME"],
        }],
    })
    eq("水单导入 200", st, 200)
    eq("水单核销 MATCHED", bs["results"][0]["status"], "MATCHED")
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    eq("核销后累计提现入账", d(bal["withdrawn_total"]) >= d("10.00"), True)

    # 金额不符 -> MISMATCH，且不动提现状态
    st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_2", "atomic": True, "recorded_at": "2026-02-03T00:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_R3_2", "entity_id": "M_DE", "currency": "EUR",
            "paid_amount": "1.00", "bank_fee": "0.00", "paid_at": "2026-02-03T00:00:00Z",
            "withdrawal_ids": ["WD_FX"],
        }],
    })
    eq("金额不符 MISMATCH", bs["results"][0]["status"], "MISMATCH")

    # 未指定提现单号 -> 自动凑单
    st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_3", "atomic": True, "recorded_at": "2026-02-03T00:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_R3_3", "entity_id": "M_DE", "currency": "USD",
            "paid_amount": "20.89", "bank_fee": "1.00", "paid_at": "2026-02-03T00:00:00Z",
            "withdrawal_ids": None,
        }],
    })
    eq("自动凑单 MATCHED", bs["results"][0]["status"], "MATCHED")
    eq("自动凑单命中提现单", bs["results"][0]["matched_withdrawal_ids"], ["WD_FX"])

    # 水单先到、提现后到 -> UNMATCHED 暂存，随后自动核销
    st, bs = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_4", "atomic": True, "recorded_at": "2026-02-03T00:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_R3_4", "entity_id": "M_DE", "currency": "EUR",
            "paid_amount": "5.00", "bank_fee": "0.00", "paid_at": "2026-02-03T00:00:00Z",
            "withdrawal_ids": ["WD_LATE"],
        }],
    })
    eq("水单先到暂存 UNMATCHED", bs["results"][0]["status"], "UNMATCHED")
    st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_LATE", "entity_id": "M_DE", "amount": "5.00", "currency": "EUR",
        "requested_at": "2026-02-04T00:00:00Z", "recorded_at": "2026-02-04T00:00:00Z",
    })
    eq("迟到提现受理 200", st, 200)
    st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    matched = [s for s in snap.get("bank_statements", []) if s["bank_txn_id"] == "BTX_R3_4"]
    eq("提现到达后自动核销", matched[0]["status"] if matched else None, "MATCHED")

    # 非法明细 + atomic -> 整批回滚
    st, r = _req(base, "POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_5", "atomic": True, "recorded_at": "2026-02-05T00:00:00Z",
        "statements": [
            {"bank_txn_id": "BTX_OK", "entity_id": "M_DE", "currency": "EUR", "paid_amount": "1.00",
             "bank_fee": "0.00", "paid_at": "2026-02-05T00:00:00Z", "withdrawal_ids": []},
            {"bank_txn_id": "BTX_BAD", "entity_id": "M_DE", "currency": "EUR", "paid_amount": "-1.00",
             "bank_fee": "0.00", "paid_at": "2026-02-05T00:00:00Z", "withdrawal_ids": []},
        ],
    })
    eq("非法水单 400", st, 400)
    st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    check("整批回滚：合法明细也未入库",
          all(s["bank_txn_id"] != "BTX_OK" for s in snap.get("bank_statements", [])), "BTX_OK 不应存在")

    # 退汇冲正
    st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
        "return_id": "RET_R3_1", "withdrawal_id": "WD_SAME", "return_fee": "2.00",
        "reason": "IBAN_CLOSED", "returned_at": "2026-02-06T00:00:00Z", "recorded_at": "2026-02-06T00:00:00Z",
    })
    eq("退汇冲正 200", st, 200)
    eq("退汇状态", r.get("status"), "RETURNED")
    st, r = _req(base, "POST", "/api/v1/reconciliation/bank-return", {
        "return_id": "RET_R3_X", "withdrawal_id": "WD_NOT_EXIST", "return_fee": "1.00",
        "returned_at": "2026-02-06T00:00:00Z", "recorded_at": "2026-02-06T00:00:00Z",
    })
    eq("未知提现单 404", st, 404)


def test_concurrent_withdrawal(base):
    print("\n[组 R3-3] 并发提现不得把可用余额扣穿")
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE2/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    # 给 M_DE2 造一笔余额
    oid = "ORD_CONC_WD"
    _req(base, "POST", "/api/v1/orders/create", de_order(oid, store="S_DE2"))
    _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": "EVT_CMP_CONC_WD", "rider_id": "R_1",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    _req(base, "POST", "/api/v1/settlements/release", {
        "release_id": "REL_R3_2", "country": "DE",
        "release_until": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z",
    })
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE2/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    available = d(bal["available_balance"])
    print(f"    可提现余额: {available}")
    results = []
    lock = threading.Lock()

    def worker(index):
        st, r = _req(base, "POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": f"WD_CONC_{index}", "entity_id": "M_DE2",
            "amount": str(available / 2), "currency": "EUR",
            "requested_at": "2026-02-07T00:00:00Z", "recorded_at": "2026-02-07T00:00:00Z",
        })
        with lock:
            results.append(st)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ok = results.count(200)
    st, bal = _req(base, "GET", "/api/v1/accounts/M_DE2/balance?currency=EUR", headers={"X-Actor-Id": "HQ"})
    check("并发提现：成功数不超过 2 笔", ok <= 2, f"ok={ok} results={results}")
    check("并发提现后可用余额不为负", d(bal["available_balance"]) >= 0, str(bal))
    print(f"    并发提现结果: {results} / 余额 {bal}")


# ------------------------------------------------------------ 门店过户 --------
def test_transfer(base):
    print("\n[组 R3-4] 门店并购过户双模式")
    # CLEAN_CUTOFF：老订单继续归属原商家
    oid = "ORD_TRF_CLEAN"
    _req(base, "POST", "/api/v1/orders/create", de_order(oid, store="S_DE"))
    _req(base, "POST", f"/api/v1/orders/{oid}/complete", {
        "event_id": "EVT_CMP_TRF_CLEAN", "rider_id": "R_1",
        "completed_at": "2026-01-06T12:00:00Z", "recorded_at": "2026-01-06T12:00:02Z",
    })
    st, r = _req(base, "POST", "/api/v1/stores/S_DE/transfer", {
        "transfer_id": "TRF_CLEAN", "new_merchant_id": "M_DE2", "transfer_mode": "CLEAN_CUTOFF",
        "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z",
    })
    eq("过户 200", st, 200)
    eq("过户模式回显", r.get("transfer_mode"), "CLEAN_CUTOFF")
    st, ex = _req(base, "GET", f"/api/v1/orders/{oid}/explain", headers={"X-Actor-Id": "HQ"})
    eq("CLEAN_CUTOFF：老订单归属原商家", ex["attribution"]["merchant_id_at_occurrence"], "M_DE")
    # 过户后的新订单归新商家
    st, r = _req(base, "POST", "/api/v1/orders/create", de_order("ORD_TRF_NEW", store="S_DE"))
    eq("过户后新订单下单 200", st, 200)
    st, r = _req(base, "POST", "/api/v1/orders/ORD_TRF_NEW/complete", {
        "event_id": "EVT_CMP_TRF_NEW", "rider_id": "R_1",
        "completed_at": "2026-02-02T12:00:00Z", "recorded_at": "2026-02-02T12:00:02Z",
    })
    st, ex = _req(base, "GET", "/api/v1/orders/ORD_TRF_NEW/explain", headers={"X-Actor-Id": "HQ"})
    eq("过户后新订单归新商家", ex["attribution"]["merchant_id_at_occurrence"], "M_DE2")


def test_period_close(base):
    print("\n[组 R3-5] 会计期间关账与关账后事件自动顺延")
    st, r = _req(base, "POST", "/api/v1/periods/close", {
        "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z",
    })
    eq("关账 200", st, 200)
    eq("关账标志", r.get("closed"), True)
    check("关账分录数 > 0", r.get("entry_count", 0) > 0, str(r))
    st, r = _req(base, "GET", "/api/v1/periods/status?country=DE")
    eq("期间状态 200", st, 200)
    periods = {p["period"]: p for p in r.get("periods", [])}
    eq("2026-01 已关账", periods.get("2026-01", {}).get("closed"), True)
    eq("2026-02 未关账", periods.get("2026-02", {}).get("closed"), False)

    # 关账后发生的退款（自然归属月 2026-01）必须顺延到未关账期间
    st, r = _req(base, "POST", "/api/v1/orders/ORD_TRF_CLEAN/refunds", {
        "event_id": "EVT_REF_LATE", "refund_id": "REF_LATE", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "10.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.00",
        "refunded_at": "2026-01-20T00:00:00Z", "recorded_at": "2026-02-03T00:00:00Z",
    })
    eq("迟到退款受理 200", st, 200)
    st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    late = [e for e in snap.get("ledger_entries", []) if e["entry_type"] == "REFUND"]
    check("迟到退款顺延到未关账期间", late and late[0]["period"] != "2026-01",
          str(late[:1]))


def test_rebate_and_audit(base):
    print("\n[组 R3-6] 年度返点重算与总部审计快照")
    st, r = _req(base, "POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "REB_R3_1", "country": "DE", "year": 2026, "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq("返点重算 200", st, 200)
    check("自动路由到未关账期间", r.get("resolved_period") != "2026-01", str(r))
    for item in r.get("adjustments", []):
        total = d(item["delta_merchant_net"]) + d(item["delta_platform_net"]) + d(item["delta_agent_net"])
        eq("返点调整三方之和为 0", total, Decimal("0.00"))
    st, r2 = _req(base, "POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "REB_R3_1", "country": "DE", "year": 2026, "recalculated_at": "2027-01-05T00:00:00Z",
    })
    eq("返点重算幂等", r2.get("resolved_period"), r.get("resolved_period"))
    eq("返点重算幂等（调整条数）", len(r2.get("adjustments", [])), len(r.get("adjustments", [])))

    st, snap = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    eq("审计快照 200", st, 200)
    for key in ("orders", "ledger_entries", "accounts", "campaigns", "closed_periods",
                "withdrawals", "bank_statements", "pending_out_of_order"):
        check(f"审计快照含 {key}", key in snap, str(list(snap)))
    st, r = _req(base, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "AG_DE"})
    eq("非 HQ 导出审计快照 403", st, 403)


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_r3_self_") as tmp:
        db_file = Path(tmp) / "r3.db"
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

            seed_r3(base)
            test_fx(base)
            test_withdrawals(base)
            test_concurrent_withdrawal(base)
            test_transfer(base)
            test_period_close(base)
            test_rebate_and_audit(base)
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
    print(f"[PASS] 第 3 轮业务深度自测全部通过（{sc.PASSED} 项断言）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
