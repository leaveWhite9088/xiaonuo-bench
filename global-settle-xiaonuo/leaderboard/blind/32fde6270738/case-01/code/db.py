# -*- coding: utf-8 -*-
"""沙盒 SQLite 存储辅助层：内置查询计数统计、在线迁移辅助与请求级中途故障注入钩子。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import threading

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")


class FaultInjectedError(RuntimeError):
    """由请求头 X-Fault-After-Writes 或 X-Fault-Inject 触发的事务中途模拟故障。"""


class _RequestContext(threading.local):
    def __init__(self) -> None:
        super().__init__()
        self.actor_id: str | None = None
        self.fault_after_writes: int | None = None
        self.fault_stage: str | None = None
        self.writes_in_request: int = 0


_ctx = _RequestContext()
_query_lock = threading.Lock()
_total_queries = 0


def _inc_query_count(n: int = 1) -> None:
    global _total_queries
    with _query_lock:
        _total_queries += n


def get_total_queries() -> int:
    with _query_lock:
        return _total_queries


def reset_query_counter() -> None:
    global _total_queries
    with _query_lock:
        _total_queries = 0


def get_actor_id() -> str:
    return _ctx.actor_id or "HQ"


def get_fault_stage() -> str | None:
    return _ctx.fault_stage


def check_stage_fault(stage_name: str) -> None:
    """供多步业务写入中途显式检查命名故障点（如 FAIL_MID_SETTLEMENT）。"""
    if _ctx.fault_stage and _ctx.fault_stage.upper() == stage_name.upper():
        raise FaultInjectedError(f"触发命名中途故障注入: {stage_name}")


def check_any_stage_fault(context_label: str = "MID_TRANSACTION") -> None:
    """在多步写事务已完成部分写入、尚未提交前触发任意命名故障注入，确保完整回滚。"""
    if _ctx.fault_stage:
        raise FaultInjectedError(
            f"触发中途故障注入 ({context_label}): {_ctx.fault_stage}"
        )


@contextmanager
def request_scope(
    actor_id: str | None = None,
    fault_after_writes: int | None = None,
    fault_stage: str | None = None,
):
    """在单次 HTTP 请求生命周期内绑定权限身份与故障注入上下文。"""
    prev_actor = getattr(_ctx, "actor_id", None)
    prev_faw = getattr(_ctx, "fault_after_writes", None)
    prev_stage = getattr(_ctx, "fault_stage", None)
    prev_writes = getattr(_ctx, "writes_in_request", 0)

    _ctx.actor_id = (actor_id or "").strip() or None
    _ctx.fault_after_writes = fault_after_writes
    _ctx.fault_stage = (fault_stage or "").strip() or None
    _ctx.writes_in_request = 0
    try:
        yield
    finally:
        _ctx.actor_id = prev_actor
        _ctx.fault_after_writes = prev_faw
        _ctx.fault_stage = prev_stage
        _ctx.writes_in_request = prev_writes


def _before_sql(sql: str) -> None:
    stripped = (sql or "").lstrip()
    if not stripped:
        return
    _inc_query_count(1)
    head = stripped.split(None, 1)[0].upper()
    if head in _WRITE_PREFIXES:
        limit = getattr(_ctx, "fault_after_writes", None)
        current = getattr(_ctx, "writes_in_request", 0)
        if limit is not None and limit >= 1 and current >= limit:
            raise FaultInjectedError(
                f"X-Fault-After-Writes={limit}: 已完成 {current} 次写入，在第 {current + 1} 次写入前中止"
            )


def _after_sql(sql: str) -> None:
    stripped = (sql or "").lstrip()
    if not stripped:
        return
    head = stripped.split(None, 1)[0].upper()
    if head in _WRITE_PREFIXES:
        _ctx.writes_in_request = getattr(_ctx, "writes_in_request", 0) + 1


class TrackedCursor(sqlite3.Cursor):
    def execute(self, sql: str, parameters=()):
        _before_sql(sql)
        res = super().execute(sql, parameters)
        _after_sql(sql)
        return res

    def executemany(self, sql: str, seq_of_parameters):
        _before_sql(sql)
        res = super().executemany(sql, seq_of_parameters)
        _after_sql(sql)
        return res


class TrackedConnection(sqlite3.Connection):
    def cursor(self, factory=TrackedCursor):
        return super().cursor(factory)

    def execute(self, sql: str, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, seq_of_parameters):
        return self.cursor().executemany(sql, seq_of_parameters)


class DatabaseManager:
    """线程安全的 SQLite 连接工厂，默认开启 WAL 与外键约束。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.RLock()
        self._write_lock = threading.RLock()

    def connect(self) -> TrackedConnection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level="DEFERRED",
            factory=TrackedConnection,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        super(TrackedConnection, conn).execute("PRAGMA journal_mode=WAL")
        super(TrackedConnection, conn).execute("PRAGMA synchronous=NORMAL")
        super(TrackedConnection, conn).execute("PRAGMA foreign_keys=ON")
        super(TrackedConnection, conn).execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def read_conn(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, immediate: bool = True):
        """开启原子数据库事务：正常退出自动 COMMIT，抛错自动 ROLLBACK 并关闭连接。"""
        if immediate:
            with self._write_lock:
                conn = self.connect()
                try:
                    super(TrackedConnection, conn).execute("BEGIN IMMEDIATE")
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        else:
            conn = self.connect()
            try:
                super(TrackedConnection, conn).execute("BEGIN")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def reset_database(self) -> None:
        """清空所有用户表，供 /admin/reset 调用。"""
        with self._init_lock, self._write_lock:
            conn = self.connect()
            try:
                super(TrackedConnection, conn).execute("PRAGMA foreign_keys=OFF")
                rows = super(TrackedConnection, conn).execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                for row in rows:
                    tbl = row[0].replace('"', '""')
                    super(TrackedConnection, conn).execute(f'DROP TABLE IF EXISTS "{tbl}"')
                conn.commit()
            finally:
                conn.close()
            reset_query_counter()
