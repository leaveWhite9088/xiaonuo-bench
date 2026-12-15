# -*- coding: utf-8 -*-
"""版本化在线迁移：只追加迁移步骤，严禁删表重建。

- 每一轮迭代新增一个 ``_mNNNN_*`` 步骤并登记到 MIGRATIONS；已上线库启动时只补跑缺失的版本。
- 所有 DDL 都是幂等的（IF NOT EXISTS / 先查 PRAGMA table_info 再 ADD COLUMN），老数据原样保留。
- 迁移与版本号写入在同一个事务里提交（不用 executescript，它会隐式提交破坏原子性）。
- 每次启动先做一次结构对账（reconcile）再补跑缺失的版本：线上老库是由更早版本的代码写出来的，
  不假设它与当前 DDL 逐列一致——以“当前代码声明的结构”为准，只补缺失的表 / 列 / 索引，
  不重建、不删、不改旧值；先对账，待补跑的迁移步骤才不会踩到老库缺的列。
"""
from __future__ import annotations

import re
import sqlite3
from typing import Callable

from core import timeutil as tu

SCHEMA_VERSION = 3

_Row = tuple          # PRAGMA table_info 的一行：(cid, name, type, notnull, dflt_value, pk)

# sqlite_master 里保存的建表 / 建索引语句会被 SQLite 规范化掉 IF NOT EXISTS，重放前要补回去
_WITHOUT_IF_NOT_EXISTS = re.compile(r"^CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)\s+(?!IF\s+NOT\s+EXISTS)", re.IGNORECASE)


def migrate(conn: sqlite3.Connection) -> tuple[int, ...]:
    """把库升级到最新版本，返回本次实际补跑的版本号列表。"""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    # 先补齐结构再补跑迁移步骤：待补跑的步骤会读写老表上的列、在上面建索引，老库缺列时步骤会先行失败。
    # 步骤里的数据回填不受影响——它们写在步骤里，照常执行。
    reconcile(conn)
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    done: list[int] = []
    for version, step in MIGRATIONS:
        if version in applied:
            continue
        step(conn)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (version, tu.key(tu.utcnow()))
        )
        done.append(version)
    return tuple(done)


def _replayable(sql: str) -> str:
    return _WITHOUT_IF_NOT_EXISTS.sub(
        lambda match: f"CREATE {match.group(1) or ''}{match.group(2)} IF NOT EXISTS ", sql.lstrip(), count=1
    )


def declared_schema() -> tuple[list[tuple[str, str, list[_Row]]], list[tuple[str, str]]]:
    """当前代码声明的结构：在空库上跑一遍全部迁移步骤，读回每张表的建表语句、列清单，以及全部索引语句。"""
    memory = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for _, step in MIGRATIONS:
            step(memory)
        tables = [
            (name, sql, memory.execute(f"PRAGMA table_info({name})").fetchall())
            for name, sql in memory.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            )
        ]
        indexes = [
            (name, _replayable(sql)) for name, sql in memory.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY rowid"
            )
        ]
    finally:
        memory.close()
    return [(name, _replayable(sql), columns) for name, sql, columns in tables], indexes


def reconcile(conn: sqlite3.Connection) -> tuple[str, ...]:
    """结构对账：补齐这个库里相对“当前代码声明的结构”所缺失的表、列与索引，返回补上的“表.列”清单。

    既有列的类型与数据一律不动；补上的列对老行取声明里的默认值。历史升级新增的列都带默认值，
    声明为“非空且无默认值”的列只在整表新建时一并建成，老库里不会缺失；真遇到缺失，SQLite 不允许
    在线补加这种约束，只能先加成可空列。
    """
    tables, indexes = declared_schema()
    added: list[str] = []
    for name, create_sql, columns in tables:
        conn.execute(create_sql)
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}
        for _, column, declared_type, declared_not_null, default, _ in columns:
            if column in present:
                continue
            if default is None:
                ddl = declared_type
            else:
                ddl = f"{declared_type} {'NOT NULL ' if declared_not_null else ''}DEFAULT {default}"
            conn.execute(f"ALTER TABLE {name} ADD COLUMN {column} {ddl}")
            added.append(f"{name}.{column}")
    for _, create_index in indexes:
        conn.execute(create_index)
    return tuple(added)


def add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """在线加列：仅当列缺失时 ALTER TABLE ADD COLUMN（DDL 必须自带 DEFAULT），既有行自动得到默认值。"""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def create_index(conn: sqlite3.Connection, name: str, table: str, columns: str, where: str | None = None) -> None:
    ddl = f"CREATE INDEX IF NOT EXISTS {name} ON {table}({columns})"
    if where:
        ddl += f" WHERE {where}"
    conn.execute(ddl)


# ---------------------------------------------------------------- Round 1（#01–#12）
_V1_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS sequences (name TEXT PRIMARY KEY, value INTEGER NOT NULL)",

    # 组织节点：双时间线版本表，每次 upsert 追加一个版本（生效时间 effective_from + 知晓时间 recorded_at）
    """CREATE TABLE IF NOT EXISTS org_nodes (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id      TEXT NOT NULL UNIQUE,
        node_id        TEXT NOT NULL,
        node_type      TEXT NOT NULL,
        parent_id      TEXT,
        country        TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        metadata       TEXT NOT NULL DEFAULT '{}',
        content_hash   TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_org_nodes_node ON org_nodes(node_id, recorded_at, effective_from, seq)",

    # 门店营业状态事件（同为双时间线）
    """CREATE TABLE IF NOT EXISTS store_status_events (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id       TEXT NOT NULL UNIQUE,
        store_id       TEXT NOT NULL,
        status         TEXT NOT NULL,
        reason         TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        content_hash   TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, recorded_at, effective_from, seq)",

    # 骑手档案版本表
    """CREATE TABLE IF NOT EXISTS rider_profiles (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id       TEXT NOT NULL,
        agent_id       TEXT,
        country        TEXT,
        tier           TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        content_hash   TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_rider_profiles_rider ON rider_profiles(rider_id, recorded_at, effective_from, seq)",

    # 国家清结算规则：不可变版本（rule_id + published_at 唯一），payload 保存完整原始 JSON
    """CREATE TABLE IF NOT EXISTS rules (
        seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id             TEXT NOT NULL,
        country             TEXT NOT NULL,
        settlement_currency TEXT NOT NULL,
        currency_decimals   INTEGER NOT NULL,
        effective_from      TEXT NOT NULL,
        effective_to        TEXT,
        published_at        TEXT NOT NULL,
        content_hash        TEXT NOT NULL,
        payload             TEXT NOT NULL,
        UNIQUE(rule_id, published_at))""",
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, published_at, effective_from)",

    # 订单主档：保存完整创建报文，后续轮次可据此无损派生新字段
    """CREATE TABLE IF NOT EXISTS orders (
        order_id        TEXT PRIMARY KEY,
        country         TEXT NOT NULL,
        status          TEXT NOT NULL,
        channel         TEXT,
        store_id        TEXT NOT NULL,
        rider_id        TEXT,
        merchant_id     TEXT NOT NULL,
        agent_id        TEXT NOT NULL,
        order_currency  TEXT NOT NULL,
        currency        TEXT NOT NULL,
        rule_seq        INTEGER NOT NULL,
        fx_rate         TEXT NOT NULL,
        customer_paid   TEXT NOT NULL,
        ordered_at      TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        create_event_id TEXT NOT NULL,
        payload         TEXT NOT NULL,
        content_hash    TEXT NOT NULL)""",

    # 订单事件流：create / complete / cancel 统一落流，先于 create 到达的终态事件在此暂存
    """CREATE TABLE IF NOT EXISTS order_events (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id     TEXT NOT NULL,
        event_id     TEXT NOT NULL,
        event_type   TEXT NOT NULL,
        business_at  TEXT NOT NULL,
        recorded_at  TEXT NOT NULL,
        payload      TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        response     TEXT,
        UNIQUE(order_id, event_id))""",

    # 结算定价留痕：一单一条，记录当时命中的规则版本、税率拆分、费率与五方分账
    """CREATE TABLE IF NOT EXISTS settlements (
        order_id        TEXT PRIMARY KEY,
        entry_id        TEXT NOT NULL UNIQUE,
        kind            TEXT NOT NULL,
        status          TEXT NOT NULL,
        country         TEXT NOT NULL,
        merchant_id     TEXT NOT NULL,
        agent_id        TEXT NOT NULL,
        rider_id        TEXT,
        currency        TEXT NOT NULL,
        period          TEXT NOT NULL,
        rule_seq        INTEGER NOT NULL,
        rule_id         TEXT NOT NULL,
        fx_rate         TEXT NOT NULL,
        commission_base TEXT NOT NULL,
        platform_rate   TEXT NOT NULL,
        agent_rate      TEXT NOT NULL,
        stage           TEXT,
        fault_party     TEXT,
        occurred_at     TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        detail          TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_settlements_merchant_period ON settlements(merchant_id, period)",

    # 商家月度计佣累计（阶梯档位匹配用的“当月已完成订单累计不含税成交额”）
    """CREATE TABLE IF NOT EXISTS merchant_period_gmv (
        merchant_id TEXT NOT NULL,
        period      TEXT NOT NULL,
        gmv         TEXT NOT NULL,
        PRIMARY KEY (merchant_id, period))""",

    # 五方分录总账：每条分录的 merchant+platform+agent+rider+tax 恒等于 customer_cash_delta
    """CREATE TABLE IF NOT EXISTS ledger_entries (
        seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id            TEXT NOT NULL UNIQUE,
        order_id            TEXT,
        entry_type          TEXT NOT NULL,
        period              TEXT NOT NULL,
        country             TEXT NOT NULL,
        currency            TEXT NOT NULL,
        merchant_id         TEXT,
        agent_id            TEXT,
        rider_id            TEXT,
        merchant_delta      TEXT NOT NULL,
        platform_delta      TEXT NOT NULL,
        agent_delta         TEXT NOT NULL,
        rider_delta         TEXT NOT NULL,
        tax_delta           TEXT NOT NULL,
        customer_cash_delta TEXT NOT NULL,
        occurred_at         TEXT NOT NULL,
        recorded_at         TEXT NOT NULL,
        explanation         TEXT NOT NULL,
        funds_stage         TEXT NOT NULL,
        due_at              TEXT,
        release_id          TEXT,
        released_at         TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_release ON ledger_entries(funds_stage, country, due_at)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, seq)",

    # 担保释放批次（release_id 幂等）
    """CREATE TABLE IF NOT EXISTS releases (
        release_id            TEXT PRIMARY KEY,
        country               TEXT,
        release_until         TEXT NOT NULL,
        recorded_at           TEXT NOT NULL,
        released_orders_count INTEGER NOT NULL,
        content_hash          TEXT NOT NULL)""",

    # 多资金池账户：实体 × 币种 一行，金额全部以十进制字符串落库
    """CREATE TABLE IF NOT EXISTS accounts (
        entity_id          TEXT NOT NULL,
        currency           TEXT NOT NULL,
        pending            TEXT NOT NULL DEFAULT '0',
        settled            TEXT NOT NULL DEFAULT '0',
        frozen             TEXT NOT NULL DEFAULT '0',
        debt               TEXT NOT NULL DEFAULT '0',
        withdrawn_total    TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY (entity_id, currency))""",
)


def _m0001_initial(conn: sqlite3.Connection) -> None:
    for statement in _V1_STATEMENTS:
        conn.execute(statement)


def _m0002_round2(conn: sqlite3.Connection) -> None:
    # 第 2 轮迁移体量较大，放在独立模块；它复用了本模块的 add_columns / create_index，故在此延迟导入
    from storage.schema_round2 import migrate_round2
    migrate_round2(conn)


def _m0003_round3(conn: sqlite3.Connection) -> None:
    from storage.schema_round3 import migrate_round3
    migrate_round3(conn)


MIGRATIONS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (1, _m0001_initial),
    (2, _m0002_round2),
    (3, _m0003_round3),
)
