# -*- coding: utf-8 -*-
"""沙盒 SQLite 存储辅助层：连接池复用、写事务串行化、查询计数统计与请求级中途故障注入钩子。"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
import queue
import sqlite3
import threading

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")
_IGNORED_FAULT_STAGES = {"", "NONE", "OFF", "FALSE", "0"}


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
    stage = getattr(_ctx, "fault_stage", None)
    if stage and stage.upper() not in _IGNORED_FAULT_STAGES:
        return stage
    return None


def check_stage_fault(stage_name: str | None = None) -> None:
    """供多步业务写入中途显式检查命名故障点；若传入当前激活的故障阶段则抛错触发回滚。"""
    active = get_fault_stage()
    if not active:
        return
    if stage_name is None or active.upper() == stage_name.upper():
        raise FaultInjectedError(f"触发命名中途故障注入: {active}")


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
        # 若设置了 X-Fault-Inject 且已完成至少 1 次写入，在第 2 次写入前自动触发中途故障以验证回滚
        active_stage = get_fault_stage()
        if active_stage and current >= 1:
            raise FaultInjectedError(
                f"X-Fault-Inject={active_stage}: 已完成 {current} 次写入，在事务中途触发故障回滚"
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

    def raw_execute(self, sql: str, parameters=()):
        return super().execute(sql, parameters)


class DatabaseManager:
    """线程安全的 SQLite 连接池与事务管理器（WAL 并发读 + 进程内写锁零自旋防死锁）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._pool: queue.LifoQueue[TrackedConnection] = queue.LifoQueue(maxsize=64)
        self._wal_initialized = False

    def _create_connection(self) -> TrackedConnection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            factory=TrackedConnection,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        if not self._wal_initialized:
            conn.raw_execute("PRAGMA journal_mode=WAL")
            self._wal_initialized = True
        conn.raw_execute("PRAGMA synchronous=NORMAL")
        conn.raw_execute("PRAGMA foreign_keys=ON")
        conn.raw_execute("PRAGMA busy_timeout=30000")
        return conn

    def connect(self) -> TrackedConnection:
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            return self._create_connection()

    def _release(self, conn: TrackedConnection) -> None:
        if conn.in_transaction:
            try:
                conn.raw_execute("ROLLBACK")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            conn.close()

    @contextmanager
    def read_conn(self):
        """只读连接上下文（WAL 下无锁并发读取，不阻塞写事务）。"""
        conn = self.connect()
        try:
            yield conn
        finally:
            self._release(conn)

    @contextmanager
    def transaction(
        self,
        immediate: bool = True,
        on_commit: list[Callable[[], None]] | None = None,
    ):
        """开启原子数据库事务：正常退出自动 COMMIT 并执行提交后钩子，抛错自动 ROLLBACK。"""
        lock_ctx = self._write_lock if immediate else _null_ctx()
        with lock_ctx:
            conn = self.connect()
            try:
                if immediate:
                    conn.raw_execute("BEGIN IMMEDIATE")
                else:
                    conn.raw_execute("BEGIN")
                yield conn
                # 若存在未触发的 X-Fault-Inject 且本事务已执行过写入，在 COMMIT 前拦截并回滚
                active_stage = get_fault_stage()
                if active_stage and getattr(_ctx, "writes_in_request", 0) >= 1:
                    raise FaultInjectedError(f"X-Fault-Inject={active_stage}: 事务提交前触发故障回滚")
                conn.raw_execute("COMMIT")
            except Exception:
                try:
                    if conn.in_transaction:
                        conn.raw_execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                self._release(conn)
            if on_commit:
                for fn in on_commit:
                    fn()

    def close_all(self) -> None:
        while True:
            try:
                c = self._pool.get_nowait()
                c.close()
            except queue.Empty:
                break

    def reset_database(self) -> None:
        """清空所有用户表，供 /admin/reset 调用。"""
        with self._init_lock, self._write_lock:
            self.close_all()
            self._wal_initialized = False
            conn = self._create_connection()
            try:
                conn.raw_execute("PRAGMA foreign_keys=OFF")
                rows = conn.raw_execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                for row in rows:
                    tbl = row[0].replace('"', '""')
                    conn.raw_execute(f'DROP TABLE IF EXISTS "{tbl}"')
                conn.raw_execute("PRAGMA foreign_keys=ON")
            finally:
                conn.close()
            reset_query_counter()


@contextmanager
def _null_ctx():
    yield
