# -*- coding: utf-8 -*-
"""第 3 轮升级自测：评测会在同一个 SQLite 文件上依次拉起第 1 轮快照 → 第 2 轮快照 → 第 3 轮终局代码，中途不清库。

这里造一个“满载第 1、2 轮数据”的库（第 1 轮造数 → 第 2 轮迁移 → 手工补一条第 2 轮格式的调整分录），
再刻意删掉一批后续轮次才加到老表上的列与全部索引——更早版本代码写出的库不保证与终局 DDL 逐列一致——
最后用第 3 轮服务启动它，验证：结构被补齐、老数据一行一列不变、老订单在第 3 轮新功能下照常可用、重启幂等。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from selftests.fixtures import CONTRACT_SPLITS
from selftests.harness import Sandbox, balance, explain
from selftests.test_round2_upgrade import AGENT, MERCH, RIDER, STORE, key, r1_order_payload, refund_body, seed_round1_database
from storage import schema

MERCH_NEW = "MERCH_R1_NEW"

# 最终代码在老表上声明、但更早版本写出的库里可能还没有的列：只挑“老行取默认值就是正确含义”的那些
LATER_COLUMNS = (
    ("accounts", "withdrawn_total"), ("accounts", "pending_withdrawal"),
    ("pool_movements", "withdrawn_total"), ("pool_movements", "pending_withdrawal"),
    ("orders", "coupon_plan"),
)

# 升级前后逐行比对的列：全部是更早版本就存在的列（终局代码只补结构，不改写这些列的值）
OLD_COLUMNS = {
    "orders": "order_id, status, merchant_id, agent_id, ordered_at, payload",
    "order_events": "order_id, event_id, event_type, business_at, response",
    "settlements": "order_id, entry_id, kind, period, commission_base, platform_commission, agent_commission, detail",
    "ledger_entries": "entry_id, order_id, entry_type, period, merchant_id, agent_id, merchant_delta, platform_delta,"
                      " agent_delta, rider_delta, tax_delta, customer_cash_delta, funds_stage, due_at, release_id,"
                      " released_at, store_id, ref_type, ref_id",
    "accounts": "entity_id, currency, pending, settled, frozen, debt",
    "pool_movements": "entity_id, currency, pending, settled, frozen, debt, ref_type, ref_id, recorded_at",
    "releases": "*", "merchant_period_gmv": "*", "org_nodes": "*", "rules": "*", "rider_profiles": "*",
}


def seed_round2_database(path: Path) -> None:
    """按第 2 轮代码的写法造库，再削成“更早版本写出的库”的样子：缺一批后续才加的列、缺全部索引。"""
    seed_round1_database(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        schema.MIGRATIONS[1][1](conn)                                   # 走到第 2 轮形态（含它自己的数据回填）
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (2, ?)", (key("2026-02-01T00:00:00Z"),))
        # 第 2 轮代码写出的一条阶梯清算调整（第 2 轮还没有 source_period 列）：占位符由列清单生成
        columns = (
            "entry_id", "order_id", "entry_type", "period", "country", "currency", "merchant_id", "agent_id",
            "rider_id", "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta",
            "customer_cash_delta", "occurred_at", "recorded_at", "explanation", "funds_stage", "due_at",
            "release_id", "released_at", "store_id", "ref_type", "ref_id",
        )
        values = (
            "LE_0004", None, "ADJUSTMENT", "2026-01", "R1", "EUR", MERCH, AGENT, None, "-3.00", "2.40", "0.60",
            "0.00", "0.00", "0.00", key("2026-01-31T23:00:00Z"), key("2026-01-31T23:00:01Z"),
            "Bracket adjustment 2026-01 for MERCH_R1", "RELEASED", None, None, None, None, "ADJUSTMENT",
            "2026-01:MERCH_R1",
        )
        conn.execute(
            f"INSERT INTO ledger_entries({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", values
        )
        for entity, delta in ((MERCH, "-3.00"), ("PLATFORM", "2.40"), (AGENT, "0.60")):
            current = conn.execute("SELECT settled FROM accounts WHERE entity_id=? AND currency='EUR'",
                                   (entity,)).fetchone()[0]
            conn.execute("UPDATE accounts SET settled=? WHERE entity_id=? AND currency='EUR'",
                         (str(Decimal(current) + Decimal(delta)), entity))
        conn.commit()
        for table, column in LATER_COLUMNS:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL").fetchall():
            conn.execute(f"DROP INDEX {name}")
        conn.commit()
    finally:
        conn.close()


def rows(db_path: Path, columns_by_table: dict | None = None) -> dict:
    """逐表逐行快照；给了 columns_by_table 就只看这些表的这些列，否则每张表都取全部列。"""
    conn = sqlite3.connect(db_path)
    try:
        tables = [name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if columns_by_table is not None:
            tables = [table for table in tables if table in columns_by_table]
        return {table: conn.execute(f"SELECT {(columns_by_table or {}).get(table, '*')} FROM {table} ORDER BY rowid").fetchall()
                for table in tables}
    finally:
        conn.close()


class Round2ToRound3UpgradeTest(unittest.TestCase):
    def assert_structure_completed(self, db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        try:
            self.assertEqual([row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")],
                             [1, 2, 3])
            _, indexes = schema.declared_schema()
            self.assertEqual({name for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}, {name for name, _ in indexes})
            # 老的调整分录补上“所针对的月份”；补回的列对老行取声明的默认值
            self.assertEqual(dict(conn.execute("SELECT entry_id, source_period FROM ledger_entries ORDER BY seq").fetchall()),
                             {"LE_0001": None, "LE_0002": None, "LE_0003": None, "LE_0004": "2026-01"})
            self.assertEqual(conn.execute("SELECT DISTINCT withdrawn_total, pending_withdrawal FROM accounts").fetchall(),
                             [("0", "0")])
        finally:
            conn.close()

    def test_round2_database_upgrades_losslessly_and_stays_operable(self):
        with tempfile.TemporaryDirectory(prefix="gs_upgrade3_") as tmp:
            db_path = Path(tmp) / "round2.db"
            seed_round2_database(db_path)
            before = rows(db_path, OLD_COLUMNS)
            with Sandbox(db_path) as c:
                self.assertEqual(rows(db_path, OLD_COLUMNS), before)                    # 老数据一行一列不变
                self.assert_structure_completed(db_path)

                status, body = c.post("/api/v1/withdrawals/request", {
                    "withdrawal_id": "WD_UP", "entity_id": MERCH, "amount": "10.00", "currency": "EUR",
                    "payout_currency": None, "requested_at": "2026-02-02T10:00:00Z", "recorded_at": "2026-02-02T10:00:02Z"})
                self.assertEqual((status, body["payout_amount"]), (200, "10.00"))    # 老库里的钱可以直接提
                status, body = c.post("/api/v1/reconciliation/bank-statements", {
                    "batch_id": "BAT_UP", "atomic": True, "recorded_at": "2026-02-03T18:00:00Z", "statements": [
                        {"bank_txn_id": "BT_UP", "entity_id": MERCH, "currency": "EUR", "paid_amount": "10.00",
                         "bank_fee": "0.00", "paid_at": "2026-02-03T17:00:00Z", "withdrawal_ids": ["WD_UP"]}]})
                self.assertEqual((status, body["results"][0]["status"]), (200, "MATCHED"))
                status, body = c.post("/api/v1/periods/close", {"country": "R1", "period": "2026-01",
                                                               "closed_at": "2026-02-10T00:00:00Z"})
                self.assertEqual((status, body["entry_count"]), (200, 4))            # 守恒校验通过后才封账
                status, body = c.post("/api/v1/rebates/recalculate", {
                    "recalc_id": "RC_UP", "country": "R1", "year": 2026, "recalculated_at": "2026-02-11T00:00:00Z",
                    "recorded_at": "2026-02-11T00:00:00Z"})
                self.assertEqual(status, 200, body)
                self.assertEqual(body["resolved_period"], "2026-02")                 # 1 月已关账 → 顺延
                status, body = c.get(f"/api/v1/accounts/{MERCH}/balance?currency=EUR")
                self.assertEqual((status, body["withdrawn_total"], body["debt_balance"]), (200, "10.00", "0.00"))
                status, body = c.get("/api/v1/orders/O_OLD1/explain")
                self.assertEqual((status, body["status"], body["ledger_entries"][0]["store_id"]), (200, "COMPLETED", STORE))

    def test_old_orders_keep_working_under_round3_features(self):
        with tempfile.TemporaryDirectory(prefix="gs_upgrade3f_") as tmp:
            db_path = Path(tmp) / "round2.db"
            seed_round2_database(db_path)
            before = rows(db_path, OLD_COLUMNS)
            with Sandbox(db_path) as c:
                self.assertEqual(rows(db_path, OLD_COLUMNS), before)
                self.assert_structure_completed(db_path)

                # 承债过户：老库里那张在途老单（O_OLD2）的商家 / 代理份额当场过户给新商家
                status, _ = c.post("/api/v1/orgs/upsert", {
                    "change_id": "C_MERCH_NEW", "node_id": MERCH_NEW, "node_type": "MERCHANT", "parent_id": AGENT,
                    "country": "R1", "effective_from": "2026-02-01T00:00:00Z", "recorded_at": "2026-02-01T00:00:00Z",
                    "metadata": {"name": MERCH_NEW}})
                self.assertEqual(status, 200)
                status, body = c.post(f"/api/v1/stores/{STORE}/transfer", {
                    "transfer_id": "TRF_UP", "new_merchant_id": MERCH_NEW, "transfer_mode": "ASSUME_LIABILITIES",
                    "effective_from": "2026-02-05T00:00:00Z", "recorded_at": "2026-02-05T00:00:00Z"})
                self.assertEqual((status, body["duplicate"]), (200, False))
                self.assertEqual((balance(c, MERCH)["pending_balance"], balance(c, MERCH_NEW)["pending_balance"]),
                                 ("0.00", "87.36"))

                # 释放：进新商家的结算池
                status, released = c.post("/api/v1/settlements/release", {
                    "release_id": "REL_UP", "country": "R1", "release_until": "2026-02-10T00:00:00Z",
                    "recorded_at": "2026-02-10T00:00:05Z"})
                self.assertEqual((status, released["released_orders_count"]), (200, 2))
                self.assertEqual((balance(c, MERCH)["settled_balance"], balance(c, MERCH_NEW)["settled_balance"]),
                                 ("84.36", "87.36"))

                # 过户生效后针对老订单的售后退款：责任由新商家承担（老结算单没有逐行拆分，按下单报文重建）
                status, refund = c.post("/api/v1/orders/O_OLD1/refunds", refund_body(
                    "ER_UP_OLD1", "RF_UP_OLD1", "FOOD_QUALITY", line_refunds=[{"line_id": "L1", "refund_amount": "53.50"}],
                    total_refund_to_customer="53.50", refunded_at="2026-02-12T10:00:00Z", recorded_at="2026-02-12T10:00:02Z"))
                self.assertEqual((status, refund["status"]), (200, "APPLIED"))
                old = explain(c, "O_OLD1")
                self.assertEqual(old["net_splits"]["merchant_net"], "48.36")
                self.assertEqual((old["ledger_entries"][1]["entry_type"], old["ledger_entries"][1]["merchant_id"]),
                                 ("REFUND", MERCH_NEW))

                # 第 3 轮代码在老规则、已过户的门店上下单：归属新商家，分账与老单分毫不差
                status, created = c.post("/api/v1/orders/create", r1_order_payload("O_NEW", "2026-02-06T12:00:00Z"))
                self.assertEqual((status, created["duplicate"]), (200, False))
                status, completed = c.post("/api/v1/orders/O_NEW/complete", {
                    "event_id": "EVT_CMP_O_NEW", "rider_id": RIDER, "completed_at": "2026-02-06T12:35:00Z",
                    "recorded_at": "2026-02-06T12:35:02Z"})
                self.assertEqual((status, completed["splits"]), (200, CONTRACT_SPLITS))
                self.assertEqual(explain(c, "O_NEW")["attribution"]["merchant_id_at_occurrence"], MERCH_NEW)

                status, periods = c.get("/api/v1/periods/status?country=R1")
                self.assertEqual([(item["period"], item["entry_count"]) for item in periods["periods"]],
                                 [("2026-01", 4), ("2026-02", 2)])

                # 年度重算：老库里那条记在原商家名下的 1 月补差，随订单迁到新商家口径下重新核定
                status, recalc = c.post("/api/v1/rebates/recalculate", {
                    "recalc_id": "RC_UP2", "country": "R1", "year": 2026, "recalculated_at": "2026-03-01T00:00:00Z",
                    "recorded_at": "2026-03-01T00:00:00Z"})
                self.assertEqual((status, recalc["resolved_period"]), (200, "2026-03"))
                self.assertEqual([(item["merchant_id"], item["delta_merchant_net"], item["delta_platform_net"],
                                   item["delta_agent_net"]) for item in recalc["adjustments"]],
                                 [(MERCH, "3.00", "-2.40", "-0.60")])

                # 过户 + 退款 + 新单 + 重算之后：老库上的账在第 3 轮口径下依然守恒，可以关账
                for period, count in (("2026-01", 4), ("2026-02", 2)):
                    status, closed = c.post("/api/v1/periods/close", {"country": "R1", "period": period,
                                                                      "closed_at": "2026-03-02T00:00:00Z"})
                    self.assertEqual((status, closed["entry_count"]), (200, count), period)
                status, snapshot = c.get("/api/v1/audit/snapshot", actor="HQ")
                self.assertEqual((status, len(snapshot["orders"]), len(snapshot["ledger_entries"])), (200, 4, 7))

    def test_restart_on_the_upgraded_database_changes_nothing(self):
        with tempfile.TemporaryDirectory(prefix="gs_upgrade3r_") as tmp:
            db_path = Path(tmp) / "round2.db"
            seed_round2_database(db_path)
            with Sandbox(db_path) as c:
                status, _ = c.post("/api/v1/withdrawals/request", {
                    "withdrawal_id": "WD_RST", "entity_id": MERCH, "amount": "10.00", "currency": "EUR",
                    "payout_currency": None, "requested_at": "2026-02-02T10:00:00Z", "recorded_at": "2026-02-02T10:00:02Z"})
                self.assertEqual(status, 200)
            upgraded = rows(db_path, None)
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(schema.migrate(conn), ())                           # 已是最新：启动迁移无事可做
            finally:
                conn.close()
            with Sandbox(db_path) as c:
                status, body = c.get(f"/api/v1/accounts/{MERCH}/balance?currency=EUR")
                self.assertEqual((status, body["pending_withdrawal"]), (200, "10.00"))
            self.assertEqual(rows(db_path, None), upgraded)


if __name__ == "__main__":
    unittest.main()
