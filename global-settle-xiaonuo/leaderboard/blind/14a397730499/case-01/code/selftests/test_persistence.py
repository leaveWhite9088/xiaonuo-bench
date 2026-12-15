# -*- coding: utf-8 -*-
"""持久化自测：同一库文件重启后数据与序列号延续、迁移幂等且带版本号、/admin/reset 彻底清库。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from storage import schema
from selftests.fixtures import World
from selftests.harness import Sandbox, ServerTestCase, balance, explain


def visible_state(c: Sandbox, w: World) -> dict:
    return {
        "orders": {oid: explain(c, oid) for oid in ("O_1", "O_2")},
        "merchant": balance(c, w.merchant),
        "platform": balance(c, "PLATFORM"),
        "rule": c.get("/api/v1/rules/active?country=DE&at=2026-01-05T00:00:00Z")[1],
        "tree": c.get("/api/v1/orgs/HQ/tree")[1],
    }


class RestartPersistenceTest(unittest.TestCase):
    def test_state_survives_restart_and_migration_is_versioned(self):
        with tempfile.TemporaryDirectory(prefix="gs_persist_") as tmp:
            db_path = Path(tmp) / "persist.db"
            with Sandbox(db_path) as c:
                w = World(c)
                for order_id in ("O_1", "O_2"):
                    c.post("/api/v1/orders/create", w.order_payload(order_id))
                    c.post(f"/api/v1/orders/{order_id}/complete", {"event_id": f"EC_{order_id}", "rider_id": w.rider,
                                                                  "completed_at": "2026-01-05T12:35:00Z",
                                                                  "recorded_at": "2026-01-05T12:35:02Z"})
                c.post("/api/v1/settlements/release", {"release_id": "REL_1", "country": "DE",
                                                       "release_until": "2026-01-10T00:00:00Z",
                                                       "recorded_at": "2026-01-10T00:00:05Z"})
                before = visible_state(c, w)

            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual([row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")],
                                 list(range(1, schema.SCHEMA_VERSION + 1)))      # 版本逐级累加，从不跳号
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0], 2)
                # 迁移幂等：对已有数据的库再跑一次迁移不报错、不改数据、不重复登记版本
                self.assertEqual(schema.migrate(conn), ())
                conn.commit()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0], 2)
                self.assertEqual([row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")],
                                 list(range(1, schema.SCHEMA_VERSION + 1)))
            finally:
                conn.close()

            with Sandbox(db_path) as c:
                w = World(c)                           # 主数据重放全部幂等
                self.assertEqual(visible_state(c, w), before)
                # 服务继续可用，分录号与订单都接着往下走
                c.post("/api/v1/orders/create", w.order_payload("O_3"))
                c.post("/api/v1/orders/O_3/complete", {"event_id": "EC_3", "rider_id": w.rider,
                                                      "completed_at": "2026-01-06T12:35:00Z",
                                                      "recorded_at": "2026-01-06T12:35:02Z"})
                self.assertEqual(explain(c, "O_3")["ledger_entries"][0]["entry_id"], "LE_0003")
                self.assertEqual(balance(c, w.merchant)["pending_balance"], "87.36")
                self.assertEqual(balance(c, w.merchant)["settled_balance"], "174.72")


class ResetTest(ServerTestCase):
    def test_admin_reset_clears_everything(self):
        w = World(self.c)
        self.expect(200, *w.create("O_1"))
        self.expect(200, *w.complete("O_1"))
        self.expect(200, *w.release("REL_1", "2026-01-10T00:00:00Z"))
        body = self.expect(200, *self.c.post("/admin/reset"))
        self.assertEqual(body, {"ok": True, "reset": True})
        self.expect(404, *self.c.get("/api/v1/orders/O_1/explain"))
        self.assertEqual(balance(self.c, w.merchant)["settled_balance"], "0.00")
        self.expect(404, *self.c.get("/api/v1/rules/active?country=DE&at=2026-01-05T00:00:00Z"))
        self.expect(404, *self.c.get("/api/v1/orgs/HQ/tree"))
        # 旧 release_id 不再被占用，可以重新使用
        self.expect(200, *self.c.post("/api/v1/settlements/release", {
            "release_id": "REL_1", "country": "DE", "release_until": "2026-01-10T00:00:00Z",
        }))
        # 清库后规则缓存必须失效：版本行号从 1 重新计数，新发布的（费率不同的）规则要真正生效
        w = World(self.c, platform_rate="0.10", agent_rate="0.01")
        self.expect(200, *w.create("O_2"))
        cmp = self.expect(200, *w.complete("O_2"))
        self.assertEqual(cmp["splits"], {
            "customer_paid": "125.90", "merchant_net": "99.68", "platform_net": "9.70",
            "agent_net": "1.12", "rider_net": "6.50", "tax_amount": "8.90",
        })
        self.assertEqual(explain(self.c, "O_2")["ledger_entries"][0]["entry_id"], "LE_0001")
