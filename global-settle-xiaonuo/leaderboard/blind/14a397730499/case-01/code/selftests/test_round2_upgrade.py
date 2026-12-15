# -*- coding: utf-8 -*-
"""第 2 轮升级自测：评测会直接挂载第 1 轮写满真实数据的 SQLite 文件——这里手工造一个第 1 轮形态的库
（只执行第 1 轮的建表语句、只写第 1 轮代码会写出的行格式），再用第 2 轮服务启动它，验证：
迁移无损、老数据原样可读、老订单可以用第 2 轮新接口（退款 / 清算 / 报表）继续操作、as_of 历史可回放。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from core import timeutil as tu
from core.hashing import canonical_json
from selftests.fixtures import CONTRACT_LINES, CONTRACT_SPLITS, ZERO_SPLITS
from selftests.harness import Sandbox, balance, explain
from storage import schema

T0 = "2026-01-01T00:00:00Z"
MERCH, AGENT, STORE, RIDER = "MERCH_R1", "AGENT_R1", "STORE_R1", "RIDER_R1"

R1_RULE = {
    "rule_id": "RULE_R1", "country": "R1", "settlement_currency": "EUR", "currency_decimals": 2,
    "effective_from": T0, "effective_to": None, "published_at": T0, "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
    "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"}, "settlement_delay_days": 3,
    "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.18", "agent_rate": "0.04"}],
    "annual_rebate_tiers": [], "ext_config": {},
}

# 迁移前后逐行比对的列：全部是第 1 轮就存在的列（第 2 轮只加列，不改写这些列的值）
R1_COLUMNS = {
    "orders": "order_id, status, store_id, rider_id, merchant_id, agent_id, currency, rule_seq, fx_rate, customer_paid,"
              " ordered_at, recorded_at, payload",
    "order_events": "order_id, event_id, event_type, business_at, recorded_at, response",
    "settlements": "order_id, entry_id, kind, status, period, commission_base, platform_rate, agent_rate, detail",
    "ledger_entries": "entry_id, order_id, entry_type, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,"
                      " customer_cash_delta, funds_stage, due_at, release_id, released_at",
    "accounts": "entity_id, currency, pending, settled, frozen, debt, withdrawn_total, pending_withdrawal",
    "releases": "*",
    "merchant_period_gmv": "*",
}


def key(iso: str) -> str:
    return tu.key(tu.parse(iso))


def recorded(iso: str) -> str:
    """业务时间对应的系统知晓时间：晚两秒。"""
    return key(iso.replace(":00Z", ":02Z"))


def r1_order_payload(order_id: str, ordered_at: str) -> dict:
    return {
        "event_id": f"EVT_ORD_{order_id}", "channel": "APP", "order_id": order_id, "country": "R1", "store_id": STORE,
        "rider_id": RIDER, "order_currency": "EUR", "lines": CONTRACT_LINES, "tax_charged": None, "coupons": [],
        "delivery_pricing": {"customer_delivery_fee": "5.00", "rider_base_fee": "5.00", "distance_surcharge": "1.00",
                             "weather_surcharge": "0.00", "night_surcharge": "0.00"},
        "customer_paid": "125.90", "fx_rate": None, "ordered_at": ordered_at, "recorded_at": ordered_at.replace(":00Z", ":02Z"),
    }


def r1_completion_detail(gmv_before: str) -> dict:
    """第 1 轮 SettlementPlan.to_detail() 写出的留痕格式（没有逐行 goods 拆分、没有 version 字段）。"""
    return {
        "kind": "COMPLETE", "stage": None, "fault_party": None, "retention_ratio": "1", "tax_mode": "INCLUSIVE",
        "goods_net": "112.00", "tax_amount": "8.90",
        "tax_breakdown": {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"}, "gmv_before": gmv_before,
        "platform_rate": "0.18", "agent_rate": "0.04", "platform_commission": "20.16", "agent_commission": "4.48",
        "customer_delivery_fee": "5.00", "delivery_retained": "5.00",
        "rider": {"tier": "GOLD", "pay_mode": "FULL", "base": "5.00", "distance": "1.00", "weather": "0.00",
                  "night": "0.00", "gold_bonus": "0.50", "total": "6.50"},
        "platform_subsidy": "1.50", "splits": CONTRACT_SPLITS,
    }


def seed_round1_database(path: Path) -> None:
    """按第 1 轮代码的真实写法造库：两张已完单（一张已释放、一张仍在途）+ 一张全额退款取消单。"""
    conn = sqlite3.connect(path)
    try:
        schema.MIGRATIONS[0][1](conn)                                  # 只执行第 1 轮的建表语句
        # schema_migrations 由 migrate() 自己创建（不在建表语句里）：按第 1 轮登记成“已升级到版本 1”
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (1, ?)", (key(T0),))
        for node_id, node_type, parent in (("HQ", "HQ", None), (AGENT, "AGENT", "HQ"), (MERCH, "MERCHANT", AGENT),
                                           (STORE, "STORE", MERCH)):
            conn.execute(
                "INSERT INTO org_nodes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at,"
                " metadata, content_hash) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"C_{node_id}", node_id, node_type, parent, "R1", key(T0), key(T0), "{}", "seed"),
            )
        conn.execute(
            "INSERT INTO rider_profiles(rider_id, agent_id, country, tier, effective_from, recorded_at, content_hash)"
            " VALUES (?,?,?,?,?,?,?)", (RIDER, AGENT, "R1", "GOLD", key(T0), key(T0), "seed"),
        )
        conn.execute(
            "INSERT INTO rules(rule_id, country, settlement_currency, currency_decimals, effective_from, effective_to,"
            " published_at, content_hash, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            ("RULE_R1", "R1", "EUR", 2, key(T0), None, key(T0), "seed", canonical_json(R1_RULE)),
        )
        conn.execute("INSERT INTO sequences(name, value) VALUES ('ledger_entry', 3)")

        completed = [
            # (订单号, 下单, 完单, 分录号, 此前累计成交额, 是否已释放)
            ("O_OLD1", "2026-01-05T12:00:00Z", "2026-01-05T12:35:00Z", "LE_0001", "0.00", True),
            ("O_OLD2", "2026-01-06T12:00:00Z", "2026-01-06T12:35:00Z", "LE_0002", "112.00", False),
        ]
        parties = ((MERCH, "87.36"), ("PLATFORM", "18.66"), (AGENT, "4.48"), (RIDER, "6.50"), ("TAX", "8.90"))
        accounts: dict[str, list[Decimal]] = {}
        for order_id, ordered_at, completed_at, entry_id, gmv_before, released in completed:
            payload = r1_order_payload(order_id, ordered_at)
            response = {"ok": True, "order_id": order_id, "duplicate": False, "status": "COMPLETED",
                        "settlement_currency": "EUR", "splits": CONTRACT_SPLITS}
            conn.execute(
                "INSERT INTO orders(order_id, country, status, channel, store_id, rider_id, merchant_id, agent_id,"
                " order_currency, currency, rule_seq, fx_rate, customer_paid, ordered_at, recorded_at, create_event_id,"
                " payload, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, "R1", "COMPLETED", "APP", STORE, RIDER, MERCH, AGENT, "EUR", "EUR", 1, "1", "125.90",
                 key(ordered_at), recorded(ordered_at), payload["event_id"], canonical_json(payload), "seed"),
            )
            for event_id, event_type, at, body in (
                (f"EVT_ORD_{order_id}", "CREATE", ordered_at, payload),
                (f"EVT_CMP_{order_id}", "COMPLETE", completed_at,
                 {"event_id": f"EVT_CMP_{order_id}", "rider_id": RIDER, "completed_at": completed_at,
                  "recorded_at": completed_at.replace(":00Z", ":02Z")}),
            ):
                conn.execute(
                    "INSERT INTO order_events(order_id, event_id, event_type, business_at, recorded_at, payload,"
                    " content_hash, response) VALUES (?,?,?,?,?,?,?,?)",
                    (order_id, event_id, event_type, key(at), recorded(at), canonical_json(body), "seed",
                     None if event_type == "CREATE" else canonical_json(response)),
                )
            conn.execute(
                "INSERT INTO settlements(order_id, entry_id, kind, status, country, merchant_id, agent_id, rider_id,"
                " currency, period, rule_seq, rule_id, fx_rate, commission_base, platform_rate, agent_rate, stage,"
                " fault_party, occurred_at, recorded_at, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, entry_id, "COMPLETE", "COMPLETED", "R1", MERCH, AGENT, RIDER, "EUR", "2026-01", 1, "RULE_R1",
                 "1", "112.00", "0.18", "0.04", None, None, key(completed_at), recorded(completed_at),
                 canonical_json(r1_completion_detail(gmv_before))),
            )
            conn.execute(
                "INSERT INTO ledger_entries(entry_id, order_id, entry_type, period, country, currency, merchant_id,"
                " agent_id, rider_id, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,"
                " customer_cash_delta, occurred_at, recorded_at, explanation, funds_stage, due_at, release_id, released_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (entry_id, order_id, "SETTLEMENT", "2026-01", "R1", "EUR", MERCH, AGENT, RIDER, "87.36", "18.66",
                 "4.48", "6.50", "8.90", "125.90", key(completed_at), recorded(completed_at),
                 "Order completion settlement", "RELEASED" if released else "PENDING",
                 tu.key(tu.add_days(tu.parse(completed_at), 3)), "REL_R1" if released else None,
                 key("2026-01-10T00:00:00Z") if released else None),
            )
            for entity, delta in parties:
                pools = accounts.setdefault(entity, [Decimal(0), Decimal(0)])
                pools[1 if released else 0] += Decimal(delta)
        for entity, (pending, settled) in accounts.items():
            conn.execute("INSERT INTO accounts(entity_id, currency, pending, settled) VALUES (?,?,?,?)",
                         (entity, "EUR", str(pending), str(settled)))
        conn.execute("INSERT INTO merchant_period_gmv(merchant_id, period, gmv) VALUES (?, '2026-01', '224.00')", (MERCH,))
        conn.execute(
            "INSERT INTO releases(release_id, country, release_until, recorded_at, released_orders_count, content_hash)"
            " VALUES ('REL_R1', 'R1', ?, ?, 1, 'seed')", (key("2026-01-10T00:00:00Z"), key("2026-01-10T00:00:01Z")),
        )

        # 第 1 轮全额退款的取消单（五方全 0，仍在途）
        payload = r1_order_payload("O_OLD3", "2026-01-06T13:00:00Z")
        conn.execute(
            "INSERT INTO orders(order_id, country, status, channel, store_id, rider_id, merchant_id, agent_id,"
            " order_currency, currency, rule_seq, fx_rate, customer_paid, ordered_at, recorded_at, create_event_id,"
            " payload, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("O_OLD3", "R1", "CANCELLED", "APP", STORE, RIDER, MERCH, AGENT, "EUR", "EUR", 1, "1", "125.90",
             key("2026-01-06T13:00:00Z"), recorded("2026-01-06T13:00:00Z"), payload["event_id"], canonical_json(payload), "seed"),
        )
        cancel_at = "2026-01-06T13:10:00Z"
        cancel_body = {"event_id": "EVT_CAN_O_OLD3", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
                       "cancelled_at": cancel_at, "recorded_at": cancel_at.replace(":00Z", ":02Z")}
        for event_id, event_type, at, body, response in (
            ("EVT_ORD_O_OLD3", "CREATE", "2026-01-06T13:00:00Z", payload, None),
            ("EVT_CAN_O_OLD3", "CANCEL", cancel_at, cancel_body,
             {"ok": True, "order_id": "O_OLD3", "duplicate": False, "status": "CANCELLED", "splits": ZERO_SPLITS}),
        ):
            conn.execute(
                "INSERT INTO order_events(order_id, event_id, event_type, business_at, recorded_at, payload,"
                " content_hash, response) VALUES (?,?,?,?,?,?,?,?)",
                ("O_OLD3", event_id, event_type, key(at), recorded(at), canonical_json(body), "seed",
                 None if response is None else canonical_json(response)),
            )
        conn.execute(
            "INSERT INTO settlements(order_id, entry_id, kind, status, country, merchant_id, agent_id, rider_id, currency,"
            " period, rule_seq, rule_id, fx_rate, commission_base, platform_rate, agent_rate, stage, fault_party,"
            " occurred_at, recorded_at, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("O_OLD3", "LE_0003", "CANCEL", "CANCELLED", "R1", MERCH, AGENT, RIDER, "EUR", "2026-01", 1, "RULE_R1", "1",
             "0.00", "0.18", "0.04", "BEFORE_ACCEPT", "CUSTOMER", key(cancel_at), recorded(cancel_at), canonical_json({
                 "kind": "CANCEL", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER", "retention_ratio": "0",
                 "tax_mode": "INCLUSIVE", "goods_net": "0.00", "tax_amount": "0.00",
                 "tax_breakdown": {"FOOD": "0.00", "BEVERAGE": "0.00", "PACKAGING": "0.00"}, "gmv_before": "224.00",
                 "platform_rate": "0.18", "agent_rate": "0.04", "platform_commission": "0.00", "agent_commission": "0.00",
                 "customer_delivery_fee": "5.00", "delivery_retained": "0.00",
                 "rider": {"tier": "GOLD", "pay_mode": "NONE", "base": "0.00", "distance": "0.00", "weather": "0.00",
                           "night": "0.00", "gold_bonus": "0.00", "total": "0.00"},
                 "platform_subsidy": "0.00", "splits": ZERO_SPLITS,
             })),
        )
        conn.execute(
            "INSERT INTO ledger_entries(entry_id, order_id, entry_type, period, country, currency, merchant_id, agent_id,"
            " rider_id, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,"
            " occurred_at, recorded_at, explanation, funds_stage, due_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("LE_0003", "O_OLD3", "SETTLEMENT", "2026-01", "R1", "EUR", MERCH, AGENT, RIDER, "0.00", "0.00", "0.00",
             "0.00", "0.00", "0.00", key(cancel_at), recorded(cancel_at),
             "Order cancellation settlement (stage=BEFORE_ACCEPT, fault_party=CUSTOMER)", "PENDING",
             tu.key(tu.add_days(tu.parse(cancel_at), 3))),
        )
        conn.commit()
    finally:
        conn.close()


def refund_body(event_id: str, refund_id: str, reason: str, **fields) -> dict:
    body = {"event_id": event_id, "refund_id": refund_id, "reason": reason, "line_refunds": [],
            "refund_items_amount": None, "refund_delivery_amount": "0.00", "refund_tax_amount": None,
            "total_refund_to_customer": "0.00", "fx_rate": None, "refunded_at": "2026-01-12T10:00:00Z",
            "recorded_at": "2026-01-12T10:00:02Z"}
    body.update(fields)
    return body


class UpgradeFromRound1Test(unittest.TestCase):
    def test_round1_database_upgrades_losslessly_and_old_orders_stay_operable(self):
        with tempfile.TemporaryDirectory(prefix="gs_upgrade_") as tmp:
            db_path = Path(tmp) / "round1.db"
            seed_round1_database(db_path)
            before = self.snapshot(db_path)

            with Sandbox(db_path) as c:
                # 迁移只加表、加列：第 1 轮的每一行、每一列都原样还在
                self.assertEqual(self.snapshot(db_path), before)
                conn = sqlite3.connect(db_path)
                versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
                conn.close()
                self.assertEqual(versions, list(range(1, schema.SCHEMA_VERSION + 1)))

                self.assertEqual(balance(c, MERCH), {
                    "ok": True, "entity_id": MERCH, "currency": "EUR", "as_of": None,
                    "pending_balance": "87.36", "settled_balance": "87.36", "frozen_balance": "0.00", "debt_balance": "0.00",
                    "withdrawn_total": "0.00", "pending_withdrawal": "0.00", "available_balance": "87.36",
                })
                old = explain(c, "O_OLD1")
                self.assertEqual((old["status"], old["funds_stage"], old["net_splits"]), ("COMPLETED", "RELEASED", CONTRACT_SPLITS))
                self.assertEqual(old["tax_breakdown"], {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
                self.assertEqual((old["ledger_entries"][0]["entry_id"], old["ledger_entries"][0]["store_id"]), ("LE_0001", STORE))
                self.assertEqual((explain(c, "O_OLD2")["funds_stage"], explain(c, "O_OLD3")["funds_stage"]), ("PENDING", "PENDING"))
                self.assertEqual(explain(c, "O_OLD3")["net_splits"], ZERO_SPLITS)

                # 升级前发生的历史同样可以按知晓时间回放（账户流水已用第 1 轮的账本与释放记录播种）
                for as_of, expected in (("2026-01-05T12:00:00Z", ("0.00", "0.00")), ("2026-01-06T00:00:00Z", ("87.36", "0.00")),
                                        ("2026-01-11T00:00:00Z", ("87.36", "87.36"))):
                    body = balance(c, MERCH, as_of=as_of)
                    self.assertEqual((body["pending_balance"], body["settled_balance"]), expected, as_of)

                # 用第 2 轮新接口操作第 1 轮的老订单：已释放的走已入账资金，在途的直接冲减担保池
                status, body = c.post("/api/v1/orders/O_OLD1/refunds", refund_body(
                    "ER_OLD1", "RF_OLD1", "FOOD_QUALITY", line_refunds=[{"line_id": "L1", "refund_amount": "53.50"}],
                    total_refund_to_customer="53.50"))
                self.assertEqual((status, body["status"]), (200, "APPLIED"))
                exp = explain(c, "O_OLD1")
                self.assertEqual(exp["net_splits"], {
                    "customer_paid": "72.40", "merchant_net": "48.36", "platform_net": "9.66",
                    "agent_net": "2.48", "rider_net": "6.50", "tax_amount": "5.40",
                })
                # 老结算单没有逐行拆分，按订单报文重建后仍能得到精确的分类剩余税额
                self.assertEqual(exp["tax_breakdown"], {"FOOD": "3.50", "BEVERAGE": "1.90", "PACKAGING": "0.00"})
                self.assertEqual(exp["ledger_entries"][1]["entry_id"], "LE_0004")          # 分录号接着老库往下走
                merch = balance(c, MERCH)
                self.assertEqual((merch["pending_balance"], merch["settled_balance"]), ("87.36", "48.36"))

                status, _ = c.post("/api/v1/orders/O_OLD2/refunds", refund_body(
                    "ER_OLD2", "RF_OLD2", "ORDER_ABORTED", refund_items_amount="120.90", refund_delivery_amount="5.00",
                    total_refund_to_customer="125.90"))
                self.assertEqual(status, 200)
                self.assertEqual(explain(c, "O_OLD2")["net_splits"], ZERO_SPLITS)
                self.assertEqual(balance(c, MERCH)["pending_balance"], "0.00")
                status, released = c.post("/api/v1/settlements/release", {
                    "release_id": "REL_R2", "country": "R1", "release_until": "2026-02-01T00:00:00Z",
                    "recorded_at": "2026-02-01T00:00:01Z",
                })
                self.assertEqual((status, released["released_orders_count"]), (200, 2))   # O_OLD2（连同其退款冲减）与 O_OLD3
                self.assertEqual({explain(c, name)["funds_stage"] for name in ("O_OLD1", "O_OLD2", "O_OLD3")}, {"RELEASED"})
                self.assertEqual(balance(c, MERCH)["pending_balance"], "0.00")

                # 老订单所在月份的阶梯清算：单档下重走与实时一致，不应产生任何调整
                status, brackets = c.post("/api/v1/periods/settle-brackets", {
                    "settlement_id": "BRK_R1", "country": "R1", "period": "2026-01", "settled_at": "2026-01-31T23:00:00Z",
                    "recorded_at": "2026-01-31T23:00:01Z",
                })
                self.assertEqual((status, brackets["adjusted_merchants_count"]), (200, 0))
                invoice = c.get(f"/api/v1/merchants/{MERCH}/invoices/preview?period=2026-01&currency=EUR")[1]
                self.assertEqual((invoice["gross_customer_paid"], invoice["total_tax"], invoice["net_merchant_revenue"]),
                                 ("72.40", "5.40", "48.36"))
                statement = c.get(f"/api/v1/riders/{RIDER}/statement?currency=EUR")[1]
                self.assertEqual((statement["total_earned"], statement["completed_orders_count"], statement["cancelled_comp_count"]),
                                 ("6.50", 2, 0))
                ledger = c.get(f"/api/v1/orgs/{MERCH}/ledger")[1]
                self.assertEqual(ledger["entry_count"], 5)

    @staticmethod
    def snapshot(db_path: Path) -> dict:
        conn = sqlite3.connect(db_path)
        try:
            return {table: conn.execute(f"SELECT {columns} FROM {table} ORDER BY 1").fetchall()
                    for table, columns in R1_COLUMNS.items()}
        finally:
            conn.close()
