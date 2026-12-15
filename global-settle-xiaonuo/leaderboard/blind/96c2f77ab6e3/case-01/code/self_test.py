#!/usr/bin/env python3
"""Focused financial, ordering, authorization, rollback and concurrency checks."""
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
KEYS = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(base, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def setup(base):
    for node, kind, parent in (("HQ", "HQ", None), ("AG", "AGENT", "HQ"), ("M", "MERCHANT", "AG"), ("S", "STORE", "M")):
        status, _ = request(base, "POST", "/api/v1/orgs/upsert", {
            "change_id": "C_" + node, "node_id": node, "node_type": kind, "parent_id": parent,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}})
        assert status == 200
    status, _ = request(base, "POST", "/api/v1/riders/upsert", {
        "rider_id": "R", "agent_id": "AG", "country": "DE", "tier": "GOLD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})
    assert status == 200
    status, _ = request(base, "POST", "/api/v1/rules/publish", {
        "rule_id": "RULE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19", "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0"},
        "settlement_delay_days": 3, "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": {}})
    assert status == 200


def order(order_id, event_id, price="107.00", paid="112.00", ordered="2026-01-05T10:00:00Z"):
    return {"event_id": event_id, "channel": "APP", "order_id": order_id, "country": "DE", "store_id": "S", "rider_id": "R",
            "order_currency": "EUR", "lines": [{"line_id": "L", "sku": "X", "category": "FOOD", "unit_price": price, "qty": 1}],
            "tax_charged": None, "coupons": [], "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00",
            "distance_surcharge": "0", "weather_surcharge": "0", "night_surcharge": "0"}, "customer_paid": paid,
            "fx_rate": None, "ordered_at": ordered, "recorded_at": ordered}


def conserved(response):
    splits = response["splits"]
    assert sum((Decimal(splits[k]) for k in KEYS), Decimal(0)) == Decimal(splits["customer_paid"]), splits


def main():
    port, base = free_port(), None
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_selftest_") as tmp:
        proc = subprocess.Popen([sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port),
                                 "--db", str(Path(tmp) / "test.db")], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(50):
                try:
                    if request(base, "GET", "/health")[0] == 200:
                        break
                except Exception:
                    time.sleep(0.1)
            else:
                raise AssertionError("server did not start")
            setup(base)
            # Contract example: inclusive mixed tax is not asserted here; exact single-line result is.
            status, created = request(base, "POST", "/api/v1/orders/create", order("O1", "E1"))
            assert status == 200, created
            status, completed = request(base, "POST", "/api/v1/orders/O1/complete", {
                "event_id": "T1", "rider_id": "R", "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"})
            assert status == 200, completed
            conserved(completed)
            assert completed["splits"] == {"customer_paid": "112.00", "merchant_net": "78.00", "platform_net": "17.50",
                                            "agent_net": "4.00", "rider_net": "5.50", "tax_amount": "7.00"}, completed
            # Out-of-order completion is buffered and merged by create.
            status, pending = request(base, "POST", "/api/v1/orders/O2/complete", {
                "event_id": "T2", "rider_id": "R", "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"})
            assert status == 202 and pending["status"] == "PENDING_CREATE", pending
            status, merged = request(base, "POST", "/api/v1/orders/create", order("O2", "E2"))
            assert status == 200 and merged["status"] == "COMPLETED", merged
            # Preparing cancellation retains 30% gross and splits its embedded tax.
            assert request(base, "POST", "/api/v1/orders/create", order("O3", "E3", "53.50", "58.50", "2026-01-05T11:00:00Z"))[0] == 200
            status, cancelled = request(base, "POST", "/api/v1/orders/O3/cancel", {
                "event_id": "T3", "stage": "PREPARING", "fault_party": "CUSTOMER",
                "cancelled_at": "2026-01-05T11:02:00Z", "recorded_at": "2026-01-05T11:02:01Z"})
            assert status == 200, cancelled
            conserved(cancelled)
            assert cancelled["splits"]["customer_paid"] == "16.05" and cancelled["splits"]["tax_amount"] == "1.05", cancelled
            # Merchant fault after pickup is a zero-sum internal compensation.
            assert request(base, "POST", "/api/v1/orders/create", order("O4", "E4", "53.50", "58.50", "2026-01-05T12:00:00Z"))[0] == 200
            status, compensated = request(base, "POST", "/api/v1/orders/O4/cancel", {
                "event_id": "T4", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT",
                "cancelled_at": "2026-01-05T12:02:00Z", "recorded_at": "2026-01-05T12:02:01Z"})
            assert status == 200 and compensated["splits"]["merchant_net"] == "-5.00" and compensated["splits"]["rider_net"] == "5.00", compensated
            conserved(compensated)
            # Fault injection rolls back both order and idempotency event; retry succeeds.
            status, fault = request(base, "POST", "/api/v1/orders/create", order("O5", "E5", ordered="2026-01-05T13:00:00Z"),
                                    {"X-Fault-After-Writes": "1"})
            assert status == 500 and fault["error"] == "FAULT_INJECTED", fault
            assert request(base, "POST", "/api/v1/orders/create", order("O5", "E5", ordered="2026-01-05T13:00:00Z"))[0] == 200
            # Cross-branch access is denied.
            assert request(base, "POST", "/api/v1/orgs/upsert", {"change_id": "C_AG2", "node_id": "AG2", "node_type": "AGENT",
                    "parent_id": "HQ", "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"})[0] == 200
            status, denied = request(base, "GET", "/api/v1/orgs/M/tree", headers={"X-Actor-Id": "AG2"})
            assert status == 403 and denied["error"] == "FORBIDDEN", denied
            # Concurrent duplicate delivery produces one creation and harmless duplicates.
            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(lambda _: request(base, "POST", "/api/v1/orders/create",
                                      order("O6", "E6", ordered="2026-01-05T14:00:00Z")), range(10)))
            assert all(status == 200 for status, _ in results), results
            assert sum(not body.get("duplicate") for _, body in results) == 1, results
            print("[PASS] focused Round 1 financial/order/auth/rollback/concurrency checks")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
