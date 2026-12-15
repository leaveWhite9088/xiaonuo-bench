#!/usr/bin/env python3
"""Round 2 migration, budget concurrency, refund closure and bracket true-up tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from db import DatabaseManager
from errors import APIError
from schema import DDL
from service import SettlementService


def seed(rule=None):
    tmp = tempfile.TemporaryDirectory(prefix="gs_r2_test_")
    service = SettlementService(DatabaseManager(Path(tmp.name) / "db.sqlite"))
    for node, kind, parent in (("HQ", "HQ", None), ("AG", "AGENT", "HQ"), ("M", "MERCHANT", "AG"), ("S", "STORE", "M")):
        service.upsert_org({"change_id": "C" + node, "node_id": node, "node_type": kind, "parent_id": parent, "country": "DE",
                            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
    service.upsert_rider({"rider_id": "R", "agent_id": "AG", "country": "DE", "tier": "GOLD",
                          "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
    service.publish_rule(rule or {"rule_id": "RULE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.07", "category_tax_rates": {}, "settlement_delay_days": 1,
        "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": {}})
    return tmp, service


def order(order_id, event_id, price="107.00", paid="112.00", coupons=None, at="2026-01-05T10:00:00Z"):
    return {"event_id": event_id, "order_id": order_id, "country": "DE", "store_id": "S", "rider_id": "R", "order_currency": "EUR",
            "lines": [{"line_id": "L", "category": "FOOD", "unit_price": price, "qty": 1}], "coupons": coupons or [],
            "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "0",
                                 "weather_surcharge": "0", "night_surcharge": "0"}, "customer_paid": paid,
            "ordered_at": at, "recorded_at": at}


def complete(service, order_id, event_id, at="2026-01-05T10:30:00Z"):
    return service.complete_order(order_id, {"event_id": event_id, "rider_id": "R", "completed_at": at, "recorded_at": at})[1]


def refund(service, order_id, refund_id, items, delivery="0.00", total=None, reason="ORDER_ABORTED"):
    return service.refund_order(order_id, {"event_id": "E" + refund_id, "refund_id": refund_id, "reason": reason,
        "line_refunds": [{"line_id": "L", "refund_amount": items}], "refund_delivery_amount": delivery,
        "total_refund_to_customer": total or str(Decimal(items) + Decimal(delivery)), "refunded_at": "2026-01-10T00:00:00Z",
        "recorded_at": "2026-01-10T00:00:01Z"})[1]


def test_budget_and_full_refund():
    tmp, service = seed()
    try:
        service.upsert_campaign({"campaign_id": "CAMP", "country": "DE", "currency": "EUR", "budget_cap": "7.00",
            "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30", "min_order_amount": "0",
            "allowed_categories": [], "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"})
        def create(index):
            try:
                return service.create_order(order(f"O{index}", f"E{index}", paid="102.00", coupons=[{
                    "coupon_id": f"CP{index}", "campaign_id": "CAMP", "discount_amount": "10.00"}]))[0]
            except APIError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, (1, 2)))
        assert sorted(results) == [200, 409], results
        assert service.get_campaign("CAMP", {})[1]["budget_used"] == "7.00"
        winner = "O1" if results[0] == 200 else "O2"
        settled = complete(service, winner, "T" + winner)
        assert sum(Decimal(settled["splits"][key]) for key in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")) == Decimal("102.00")
        refund(service, winner, "RFULL", "97.00", "5.00", "102.00")
        balance = service.get_account_balance("M", {"currency": "EUR"})[1]
        assert balance["pending_balance"] == "0.00", balance
        entries = service.org_ledger("M", {})[1]["entries"]
        assert sum(Decimal(entry["merchant_delta"]) for entry in entries) == Decimal("0.00"), entries
    finally:
        tmp.cleanup()


def test_bracket_trueup():
    rule = {"rule_id": "RULE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE", "default_tax_rate": "0", "category_tax_rates": {}, "settlement_delay_days": 1,
        "commission_tiers": [{"min_gmv": "0", "max_gmv": "10000", "platform_rate": "0.18", "agent_rate": "0.04"},
                             {"min_gmv": "10000", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"}],
        "annual_rebate_tiers": [], "ext_config": {}}
    tmp, service = seed(rule)
    try:
        service.create_order(order("A", "EA", "10000.00", "10005.00"))
        service.create_order(order("B", "EB", "3000.00", "3005.00", at="2026-01-05T11:00:00Z"))
        complete(service, "A", "TA")
        complete(service, "B", "TB", "2026-01-05T11:30:00Z")
        refund(service, "A", "RA", "10000.00", "5.00", "10005.00")
        result = service.settle_brackets({"settlement_id": "BR", "country": "DE", "period": "2026-01",
                                          "settled_at": "2026-01-31T23:00:00Z", "recorded_at": "2026-01-31T23:00:01Z"})[1]
        assert result["adjusted_merchants_count"] == 1, result
        adjustment = result["adjustments"][0]
        assert adjustment["delta_platform_net"] == "120.00" and adjustment["delta_agent_net"] == "30.00", adjustment
        assert adjustment["delta_merchant_net"] == "-150.00", adjustment
    finally:
        tmp.cleanup()


def test_r1_migration_and_old_refund():
    tmp = tempfile.TemporaryDirectory(prefix="gs_migration_")
    try:
        path = Path(tmp.name) / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(DDL)
        for node, kind, parent in (("HQ", "HQ", None), ("AG", "AGENT", "HQ"), ("M", "MERCHANT", "AG"), ("S", "STORE", "M")):
            conn.execute("INSERT INTO orgs VALUES(?,?,?,?,?,?,?)", (node, kind, parent, "DE", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "{}"))
        rule = {"rule_id": "RULE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
                "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
                "tax_mode": "INCLUSIVE", "default_tax_rate": "0.07", "category_tax_rates": {}, "settlement_delay_days": 1,
                "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
                "annual_rebate_tiers": [], "ext_config": {}}
        conn.execute("INSERT INTO rules VALUES(?,?,?,?,?,?)", ("RULE", "DE", "2026-01-01T00:00:00Z", None, "2026-01-01T00:00:00Z", json.dumps(rule)))
        payload = order("OLD", "EOLD")
        splits = {"customer_paid": "112.00", "merchant_net": "78.00", "platform_net": "17.50", "agent_net": "4.00",
                  "rider_net": "5.50", "tax_amount": "7.00", "product_net": "100.00", "platform_rate": "0.18", "agent_rate": "0.04"}
        conn.execute("INSERT INTO orders(order_id,create_event_id,country,store_id,merchant_id,agent_id,rider_id,order_currency,ordered_at,recorded_at,status,terminal_at,settlement_at,released_at,rule_id,settlement_currency,currency_decimals,fx_rate,payload_json,splits_json,tax_breakdown_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("OLD", "EOLD", "DE", "S", "M", "AG", "R", "EUR", "2026-01-05T10:00:00Z", "2026-01-05T10:00:01Z", "COMPLETED",
                      "2026-01-05T10:30:00Z", "2026-01-05T10:30:00Z", "2026-01-07T00:00:00Z", "RULE", "EUR", 2, "1", json.dumps(payload), json.dumps(splits), '{"FOOD":"7.00"}'))
        conn.execute("INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("OLD", "SETTLEMENT", "2026-01", "EUR", "M", "AG", "R", "78.00", "17.50", "4.00", "5.50", "7.00", "112.00", "2026-01-05T10:30:00Z", "2026-01-05T10:30:01Z", "old"))
        conn.commit(); conn.close()
        service = SettlementService(DatabaseManager(path))
        assert service.explain_order("OLD", {})[1]["status"] == "COMPLETED"
        refund(service, "OLD", "ROLD", "107.00", "5.00", "112.00")
        balance = service.get_account_balance("M", {"currency": "EUR"})[1]
        assert balance["settled_balance"] == "0.00", balance
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    test_budget_and_full_refund()
    test_bracket_trueup()
    test_r1_migration_and_old_refund()
    print("[PASS] Round 2 migration/budget/refund/bracket checks")
