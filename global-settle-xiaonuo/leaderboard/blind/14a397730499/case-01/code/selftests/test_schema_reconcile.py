# -*- coding: utf-8 -*-
"""结构对账自测：由更早版本代码写出的库可能缺表、缺列、缺索引，终局代码启动时必须补齐，
且老行既有列的值一个都不变。逐表逐列地把声明结构里的每一列删掉再启动，验证全部能回来。
"""
from __future__ import annotations

import re
import sqlite3
import unittest

from storage import schema

Column = tuple          # (cid, name, type, notnull, dflt_value, pk)


def template() -> sqlite3.Connection:
    """一个已升到最新版本的空库，作为每个用例的起点（用 backup 逐个复制，不落盘）。"""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    schema.migrate(conn)
    return conn


def copy_of(source: sqlite3.Connection) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    source.backup(conn)
    return conn


def columns_of(conn: sqlite3.Connection, table: str) -> dict:
    """列名 -> (类型, 是否非空, 默认值, 是否主键)。"""
    return {row[1]: (row[2], row[3], row[4], row[5]) for row in conn.execute(f"PRAGMA table_info({table})")}


def indexes_of(conn: sqlite3.Connection) -> set[str]:
    return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}


def unique_columns(create_sql: str) -> set[str]:
    """建表语句里被 UNIQUE 约束引用的列：列级“x ... UNIQUE”与表级“UNIQUE(a, b)”两种写法。"""
    text = re.sub(r"\s+", " ", create_sql)
    names = set(re.findall(r"(\w+) \w+(?: NOT NULL)? UNIQUE", text))       # 列级：列名 类型 [NOT NULL] UNIQUE
    for group in re.findall(r"UNIQUE\s*\(([^)]*)\)", text):
        names.update(part.strip() for part in group.split(","))
    return names


class SchemaReconcileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fresh = template()
        tables, indexes = schema.declared_schema()
        cls.tables = tables
        cls.declared = {table: columns for table, _, columns in tables}
        cls.indexes = dict(indexes)                  # 索引名 -> 建索引语句

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fresh.close()

    def test_up_to_date_database_is_left_alone(self) -> None:
        conn = copy_of(self.fresh)
        self.addCleanup(conn.close)
        self.assertEqual(schema.migrate(conn), ())
        self.assertEqual(schema.reconcile(conn), ())
        self.assertEqual(set(self.declared) | {"schema_migrations", "sqlite_sequence"},
                         {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")})
        self.assertEqual(indexes_of(conn), set(self.indexes))

    def test_every_declared_column_is_restored_when_missing(self) -> None:
        """从最新库上删掉任意一列（连同该表的索引）再启动：列、类型、非空、默认值、索引全部回来。"""
        restorable = [(table, column) for table, _, columns in self.tables
                      for _, column, _, _, _, primary_key in columns if not primary_key]
        restored: dict[str, str | None] = {}
        for table, _, columns in self.tables:
            table_indexes = {name for name, sql in self.indexes.items() if f" ON {table}(" in sql}
            for _, column, declared_type, declared_not_null, declared_default, declared_pk in columns:
                if declared_pk:
                    continue
                with self.subTest(column=f"{table}.{column}"):
                    conn = copy_of(self.fresh)
                    try:
                        for name in table_indexes:
                            conn.execute(f"DROP INDEX {name}")
                        try:
                            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                        except sqlite3.OperationalError as exc:
                            restored[f"{table}.{column}"] = str(exc)     # 被 UNIQUE 约束引用的列 SQLite 不允许删，无从模拟
                            continue
                        conn.execute("DELETE FROM schema_migrations WHERE version>=3")   # 伪装成第 2 轮写出的库
                        self.assertNotIn(column, columns_of(conn, table))

                        self.assertEqual(schema.migrate(conn), (3,))

                        kind, not_null, default, pk = columns_of(conn, table)[column]
                        self.assertEqual((kind, pk, default), (declared_type, declared_pk, declared_default))
                        if declared_default is not None:       # 带默认值的列，非空约束也原样回来
                            self.assertEqual(not_null, declared_not_null)
                        self.assertTrue(table_indexes <= indexes_of(conn))
                        restored[f"{table}.{column}"] = None
                    finally:
                        conn.close()
        self.assertEqual(set(restored), {f"{table}.{column}" for table, column in restorable})
        # 唯一演练不到的，是 SQLite 根本不允许删的列：被 UNIQUE 约束引用的那些
        undroppable = {column for column, reason in restored.items() if reason is not None}
        self.assertEqual(undroppable, {f"{table}.{column}" for table, create_sql, _ in self.tables
                                       for column in unique_columns(create_sql)})

    def test_missing_table_is_recreated_with_its_columns_and_indexes(self) -> None:
        conn = copy_of(self.fresh)
        self.addCleanup(conn.close)
        conn.execute("DROP TABLE contracts")
        self.assertEqual(schema.migrate(conn), ())                      # 版本号已是最新：只靠结构对账补回
        self.assertEqual(
            columns_of(conn, "contracts"),
            {column: (kind, not_null, default, pk)
             for _, column, kind, not_null, default, pk in self.declared["contracts"]},
        )
        self.assertTrue({name for name, sql in self.indexes.items() if " ON contracts(" in sql} <= indexes_of(conn))

    def test_old_rows_keep_their_values_and_gain_the_default(self) -> None:
        """缺列的老库：既有列的值原样保留，补回的列对老行取声明的默认值（M2 行的其余列本来就是默认值）。"""
        conn = copy_of(self.fresh)
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO accounts(entity_id, currency, pending, settled, frozen, debt) VALUES"
                     " ('M1', 'EUR', '10.00', '90.00', '5.00', '2.00')")
        conn.execute("INSERT INTO accounts(entity_id, currency, pending, settled) VALUES ('M2', 'USD', '7.00', '3.00')")
        conn.execute("ALTER TABLE accounts DROP COLUMN withdrawn_total")
        conn.execute("ALTER TABLE accounts DROP COLUMN pending_withdrawal")

        self.assertEqual(schema.reconcile(conn), ("accounts.withdrawn_total", "accounts.pending_withdrawal"))

        self.assertEqual(
            conn.execute("SELECT entity_id, currency, pending, settled, frozen, debt, withdrawn_total, pending_withdrawal"
                         " FROM accounts ORDER BY 1, 2").fetchall(),
            [("M1", "EUR", "10.00", "90.00", "5.00", "2.00", "0", "0"), ("M2", "USD", "7.00", "3.00", "0", "0", "0", "0")],
        )

    def test_reconcile_runs_inside_the_callers_transaction(self) -> None:
        """补列与调用方的事务同生共死：外层回滚时补上的列一并撤销，提交后才真正落定。"""
        conn = copy_of(self.fresh)
        self.addCleanup(conn.close)
        conn.execute("ALTER TABLE accounts DROP COLUMN pending_withdrawal")          # 自动提交：老库确实缺这一列
        conn.execute("BEGIN")
        self.assertEqual(schema.reconcile(conn), ("accounts.pending_withdrawal",))
        conn.execute("ROLLBACK")
        self.assertNotIn("pending_withdrawal", columns_of(conn, "accounts"))
        self.assertEqual(schema.reconcile(conn), ("accounts.pending_withdrawal",))
        self.assertIn("pending_withdrawal", columns_of(conn, "accounts"))


if __name__ == "__main__":
    unittest.main()
