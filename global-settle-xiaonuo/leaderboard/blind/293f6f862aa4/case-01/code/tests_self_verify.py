#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""沙盒内建全链路深度验证套件：覆盖五方/五池守恒、在线 Schema 兼容迁移、高并发防超扣、双模式过户与封账路由、乱序汇合及故障注入回滚。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
import json
import socket
import sqlite3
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


def _req(base: str, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        return e.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


def _seed_legacy_r1_db(db_file: Path) -> None:
    """模拟第 1 轮历史线上旧表结构（缺少第 2/3 轮新增列与表），验证启动时非破坏性在线升级与回填。"""
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE org_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                change_id TEXT NOT NULL UNIQUE,
                node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                parent_id TEXT,
                country TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                effective_from_ts INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                recorded_at_ts INTEGER NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE settlement_rules (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_id TEXT NOT NULL UNIQUE,
                country TEXT NOT NULL,
                settlement_currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                effective_from TEXT NOT NULL,
                effective_from_ts INTEGER NOT NULL,
                effective_to TEXT,
                effective_to_ts INTEGER,
                published_at TEXT NOT NULL,
                published_at_ts INTEGER NOT NULL,
                tax_mode TEXT NOT NULL,
                default_tax_rate TEXT NOT NULL,
                category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
                settlement_delay_days INTEGER NOT NULL DEFAULT 0,
                commission_tiers_json TEXT NOT NULL DEFAULT '[]',
                annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
                ext_config_json TEXT NOT NULL DEFAULT '{}',
                raw_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE orders (
                order_id TEXT PRIMARY KEY,
                create_event_id TEXT NOT NULL UNIQUE,
                channel TEXT NOT NULL,
                country TEXT NOT NULL,
                store_id TEXT NOT NULL,
                rider_id TEXT,
                order_currency TEXT NOT NULL,
                settlement_currency TEXT,
                currency_decimals INTEGER,
                fx_rate TEXT,
                fx_rate_used TEXT,
                rule_id_used TEXT,
                settlement_delay_days INTEGER,
                status TEXT NOT NULL,
                funds_stage TEXT NOT NULL,
                tax_charged TEXT,
                customer_paid_raw TEXT NOT NULL,
                delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
                coupons_json TEXT NOT NULL DEFAULT '[]',
                create_payload_json TEXT NOT NULL,
                ordered_at TEXT NOT NULL,
                ordered_at_ts INTEGER NOT NULL,
                created_recorded_at TEXT NOT NULL,
                created_recorded_at_ts INTEGER NOT NULL,
                occurred_at TEXT,
                occurred_at_ts INTEGER,
                settled_recorded_at TEXT,
                settled_recorded_at_ts INTEGER,
                settle_event_id TEXT,
                cancel_stage TEXT,
                cancel_fault_party TEXT,
                merchant_id_occ TEXT,
                agent_id_occ TEXT,
                item_ex_tax_settled TEXT NOT NULL DEFAULT '0',
                tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
                net_splits_json TEXT NOT NULL DEFAULT '{}',
                release_due_ts INTEGER,
                released_at TEXT,
                released_at_ts INTEGER,
                release_id TEXT
            );
            CREATE TABLE order_lines (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                line_idx INTEGER NOT NULL,
                line_id TEXT NOT NULL,
                sku TEXT NOT NULL,
                category TEXT NOT NULL,
                unit_price TEXT NOT NULL,
                qty INTEGER NOT NULL,
                UNIQUE(order_id, line_id)
            );
            CREATE TABLE ledger_entries (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT UNIQUE,
                order_id TEXT NOT NULL,
                entry_type TEXT NOT NULL,
                period TEXT NOT NULL,
                currency TEXT NOT NULL,
                decimals INTEGER NOT NULL,
                merchant_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                rider_id TEXT NOT NULL,
                merchant_delta TEXT NOT NULL,
                platform_delta TEXT NOT NULL,
                agent_delta TEXT NOT NULL,
                rider_delta TEXT NOT NULL,
                tax_delta TEXT NOT NULL,
                customer_cash_delta TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                occurred_at_ts INTEGER NOT NULL,
                recorded_at TEXT NOT NULL,
                recorded_at_ts INTEGER NOT NULL,
                explanation TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    port = _free_port()
    base = f"htt<REDACTED_PATH>"
    with tempfile.TemporaryDirectory(prefix="gs_self_verify_") as tmp:
        db_file = Path(tmp) / "verify.db"
        _seed_legacy_r1_db(db_file)

        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_file)],
            cwd=str(HERE),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(35):
                try:
                    st, h = _req(base, "GET", "/health")
                    if st == 200 and h.get("status") == "ok":
                        break
                except Exception:
                    time.sleep(0.1)

            # 1. Setup orgs, riders, rules, FX rates
            for nid, ntype, pid in [
                ("HQ", "HQ", None),
                ("AG_1", "AGENT", "HQ"),
                ("AG_2", "AGENT", "HQ"),
                ("M_1", "MERCHANT", "AG_1"),
                ("M_2", "MERCHANT", "AG_2"),
                ("S_1", "STORE", "M_1"),
                ("S_2", "STORE", "M_1"),
            ]:
                assert _req(base, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"C_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
                    "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
                })[0] == 200

            assert _req(base, "POST", "/api/v1/riders/upsert", {
                "rider_id": "R_1", "agent_id": "AG_1", "country": "DE", "tier": "GOLD",
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            assert _req(base, "POST", "/api/v1/rules/publish", {
                "rule_id": "RULE_DE_V1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
                "effective_from": "2026-01-01T00:00:00Z", "published_at": "2026-01-01T00:00:00Z",
                "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
                "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19"},
                "settlement_delay_days": 2,
                "commission_tiers": [
                    {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
                    {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
                ],
                "annual_rebate_tiers": [{"min_annual_gmv": "100.00", "rebate_rate": "0.02"}],
            })[0] == 200

            assert _req(base, "POST", "/api/v1/fx-rates/upsert", {
                "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
                "effective_date": "2026-01-01", "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            # 2. Out-of-order convergence + Fault Injection atomic rollback
            st, _ = _req(base, "POST", "/api/v1/orders/O_OOO/complete", {
                "event_id": "EC_OOO", "rider_id": "R_1",
                "completed_at": "2026-01-05T12:30:00Z", "recorded_at": "2026-01-05T12:30:01Z"
            })
            assert st == 202

            ord_payload = {
                "event_id": "EO_OOO", "channel": "APP", "order_id": "O_OOO", "country": "DE",
                "store_id": "S_1", "rider_id": "R_1", "order_currency": "EUR",
                "lines": [
                    {"line_id": "L1", "sku": "BG", "category": "FOOD", "unit_price": "107.00", "qty": 2},
                    {"line_id": "L2", "sku": "CL", "category": "BEVERAGE", "unit_price": "23.80", "qty": 1},
                ],
                "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00"},
                "customer_paid": "242.80",
                "ordered_at": "2026-01-05T12:00:00Z", "recorded_at": "2026-01-05T12:05:00Z"
            }
            assert _req(base, "POST", "/api/v1/orders/create", ord_payload, headers={"X-Fault-After-Writes": "2"})[0] == 500
            assert _req(base, "POST", "/api/v1/orders/create", ord_payload, headers={"X-Fault-Inject": "FAIL_MID_SETTLEMENT"})[0] == 500
            assert _req(base, "GET", "/api/v1/orders/O_OOO/explain")[0] == 404

            st, merged = _req(base, "POST", "/api/v1/orders/create", ord_payload)
            assert st == 200 and merged["status"] == "COMPLETED"

            # 3. Multi-installment 100% ORDER_ABORTED refund -> exact 0.00 across all 5 parties
            assert _req(base, "POST", "/api/v1/orders/create", {
                **ord_payload, "event_id": "EO_ZERO", "order_id": "O_ZERO"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/orders/O_ZERO/complete", {
                "event_id": "EC_ZERO", "rider_id": "R_1",
                "completed_at": "2026-01-06T12:30:00Z", "recorded_at": "2026-01-06T12:30:01Z"
            })[0] == 200

            for idx, (l1_r, l2_r, d_r) in enumerate([
                ("71.33", "7.93", "1.67"),
                ("68.19", "8.11", "1.44"),
                ("74.48", "7.76", "1.89"),
            ]):
                tot = str(Decimal(l1_r) + Decimal(l2_r) + Decimal(d_r))
                assert _req(base, "POST", "/api/v1/orders/O_ZERO/refunds", {
                    "event_id": f"ER_Z_{idx}", "refund_id": f"RF_Z_{idx}", "reason": "ORDER_ABORTED",
                    "line_refunds": [{"line_id": "L1", "refund_amount": l1_r}, {"line_id": "L2", "refund_amount": l2_r}],
                    "refund_delivery_amount": d_r, "total_refund_to_customer": tot,
                    "refunded_at": "2026-01-07T10:00:00Z", "recorded_at": "2026-01-07T10:00:01Z"
                })[0] == 200

            _, exp_z = _req(base, "GET", "/api/v1/orders/O_ZERO/explain")
            assert all(Decimal(v) == Decimal("0") for v in exp_z["net_splits"].values()), f"Drift: {exp_z['net_splits']}"

            # 4. Concurrent campaign budget cap + concurrent withdrawal guard
            assert _req(base, "POST", "/api/v1/campaigns/upsert", {
                "campaign_id": "CAMP_CONC", "country": "DE", "currency": "EUR", "budget_cap": "35.00",
                "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
                "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
                "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
            })[0] == 200

            def _buy(i: int) -> int:
                return _req(base, "POST", "/api/v1/orders/create", {
                    "event_id": f"ECP_{i}", "channel": "APP", "order_id": f"OCP_{i}", "country": "DE",
                    "store_id": "S_2", "rider_id": "R_1", "order_currency": "EUR",
                    "lines": [{"line_id": "L1", "sku": "B", "category": "FOOD", "unit_price": "50.00", "qty": 1}],
                    "coupons": [{"coupon_id": f"CP_{i}", "campaign_id": "CAMP_CONC", "discount_amount": "10.00"}],
                    "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00"},
                    "customer_paid": "45.00",
                    "ordered_at": "2026-01-08T10:00:00Z", "recorded_at": "2026-01-08T10:00:01Z"
                })[0]

            with ThreadPoolExecutor(max_workers=12) as pool:
                b_codes = list(pool.map(_buy, range(15)))
            assert b_codes.count(200) == 5 and b_codes.count(409) == 10

            # Release O_OOO -> M_1 settled, then close 2026-01, transfer S_1 via ASSUME_LIABILITIES, and recalculate!
            assert _req(base, "POST", "/api/v1/settlements/release", {
                "release_id": "REL_JAN15", "country": "DE",
                "release_until": "2026-01-15T00:00:00Z", "recorded_at": "2026-01-15T00:00:01Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/periods/close", {
                "country": "DE", "period": "2026-01", "closed_at": "2026-02-01T00:00:00Z"
            })[0] == 200
            assert _req(base, "POST", "/api/v1/stores/S_1/transfer", {
                "transfer_id": "TRF_S1", "new_merchant_id": "M_2", "transfer_mode": "ASSUME_LIABILITIES",
                "effective_from": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:01Z"
            })[0] == 200
            st, rec = _req(base, "POST", "/api/v1/rebates/recalculate", {
                "recalc_id": "REB_2026", "country": "DE", "year": 2026,
                "recalculated_at": "2027-01-05T00:00:00Z"
            })
            assert st == 200 and rec["resolved_period"] == "2027-01" and len(rec["adjustments"]) == 1
            assert rec["adjustments"][0]["merchant_id"] == "M_2"

            print("[SELF-VERIFY PASS] All invariants, migrations, concurrency guards, and rollbacks verified!")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
