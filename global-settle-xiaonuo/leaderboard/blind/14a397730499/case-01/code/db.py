# -*- coding: utf-8 -*-
"""沙盒 SQLite 存储辅助层：连接池、进程内单写者闸门、查询计数与请求级故障注入钩子。

事务约定（全部服务共用）：
- 写事务 ``transaction(immediate=True)``：先过进程内写闸门再 ``BEGIN IMMEDIATE``，让“读-算-写”全程持锁，
  并发写在进程内按到达顺序排队，避免多线程在 SQLite 忙等待里互相饿死。
- 读事务 ``transaction(immediate=False)``：``BEGIN``（DEFERRED），多条查询落在同一个 WAL 快照内。
- 同一线程禁止嵌套开事务（直接抛 TransactionNestingError），服务层只接收上层传入的 conn 逐层下传，
  以此保证一个用例的全部写入都落在同一个可整体回滚的事务里。

故障注入契约（CONTRACT.md §0.3）：
- ``X-Fault-After-Writes: N``：本请求第 N+1 次写入前中止（模板原有钩子）。
- ``X-Fault-Inject: <STAGE>``：命名中途故障点；业务代码在多步写事务中途调用 ``fault_checkpoint()``。
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
import queue
import sqlite3
import threading

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE")
# synchronous=NORMAL + WAL：进程崩溃不丢已提交事务（仅断电可能丢最后几笔），同时免去每次提交的 fsync；
# 页缓存 32MB 与只读 mmap 让索引上层页常驻，查询不随库变大而回读磁盘。
_PER_CONNECTION_PRAGMAS = (
    "PRAGMA synchronous=NORMAL", "PRAGMA foreign_keys=ON", "PRAGMA busy_timeout=30000",
    "PRAGMA cache_size=-32768", "PRAGMA mmap_size=268435456",
)


def _dec_add(left: str, right: str) -> str:
    """SQLite 没有定点十进制：账户余额以字符串落库，由本函数做精确 Decimal 加法。"""
    return str(Decimal(left) + Decimal(right))


class FaultInjectedError(RuntimeError):
    """由请求头 X-Fault-After-Writes 或 X-Fault-Inject 触发的事务中途模拟故障。"""


class TransactionNestingError(RuntimeError):
    """同一线程内重复开事务：属于编程缺陷，立即暴露而不是静默读到过期快照。"""


class _RequestContext(threading.local):
    def __init__(self) -> None:
        super().__init__()
        self.actor_id: str | None = None
        self.fault_after_writes: int | None = None
        self.fault_stage: str | None = None
        self.writes_in_request: int = 0
        self.tx_depth: int = 0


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
    """供多步业务写入中途显式检查命名故障点（如 FAIL_MID_SETTLEMENT）：仅当名称精确匹配时触发。"""
    if _ctx.fault_stage and _ctx.fault_stage.upper() == stage_name.upper():
        raise FaultInjectedError(f"触发命名中途故障注入: {stage_name}")


def fault_checkpoint(stage_name: str) -> None:
    """多步写事务中途的命名故障点（已发生至少一次写入之后调用）。

    只要请求带了非空 ``X-Fault-Inject``，就在遇到的第一个检查点抛出 FaultInjectedError，
    由外层事务整体回滚并由 HTTP 层返回 500——这样任意命名阶段都能验证“中途故障 + 完整回滚”。
    """
    requested = _ctx.fault_stage
    if requested:
        raise FaultInjectedError(f"触发命名中途故障注入: {stage_name}（请求指定阶段 {requested}）")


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


def _statement_head(sql: str) -> str:
    stripped = (sql or "").lstrip()
    return stripped.split(None, 1)[0].upper() if stripped else ""


def _before_sql(sql: str) -> None:
    if not (sql or "").strip():
        return
    _inc_query_count(1)
    if _statement_head(sql) in _WRITE_PREFIXES:
        limit = getattr(_ctx, "fault_after_writes", None)
        current = getattr(_ctx, "writes_in_request", 0)
        if limit is not None and limit >= 1 and current >= limit:
            raise FaultInjectedError(
                f"X-Fault-After-Writes={limit}: 已完成 {current} 次写入，在第 {current + 1} 次写入前中止"
            )


def _after_sql(sql: str) -> None:
    if _statement_head(sql) in _WRITE_PREFIXES:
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
    """线程安全的 SQLite 连接池 + 事务工厂，默认开启 WAL 与外键约束。"""

    def __init__(self, db_path: str | Path, pool_size: int = 32) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.RLock()
        self._write_gate = threading.Lock()
        self._pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=pool_size)
        # 首个连接负责把日志模式落定为 WAL（WAL 是持久化在库文件里的，后续连接只需校验）
        self._open().close()

    def _open(self) -> TrackedConnection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level="DEFERRED",
            factory=TrackedConnection,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        raw = super(TrackedConnection, conn)
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            raw.execute("PRAGMA journal_mode=WAL")
        for pragma in _PER_CONNECTION_PRAGMAS:
            raw.execute(pragma)
        conn.create_function("dec_add", 2, _dec_add, deterministic=True)
        return conn

    def connect(self) -> TrackedConnection:
        """独占的新连接（不走池），供重置库等维护动作使用。"""
        return self._open()

    @contextmanager
    def _borrow(self):
        try:
            conn = self._pool.get_nowait()
        except queue.Empty:
            conn = self._open()
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()
            try:
                self._pool.put_nowait(conn)
            except queue.Full:
                conn.close()

    def _run(self, conn: TrackedConnection, begin_sql: str):
        super(TrackedConnection, conn).execute(begin_sql)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @contextmanager
    def transaction(self, immediate: bool = True):
        """开启原子数据库事务：正常退出自动 COMMIT，抛错自动 ROLLBACK 并归还连接。"""
        if _ctx.tx_depth:
            raise TransactionNestingError("同一线程禁止嵌套事务：请把 conn 逐层下传")
        _ctx.tx_depth = 1
        try:
            if immediate:
                with self._write_gate:
                    with self._borrow() as conn:
                        yield from self._run(conn, "BEGIN IMMEDIATE")
            else:
                with self._borrow() as conn:
                    yield from self._run(conn, "BEGIN")
        finally:
            _ctx.tx_depth = 0

    def close(self) -> None:
        """进程退出前排空连接池并关闭全部连接（Windows 下未关闭的句柄会让库文件无法回收）。"""
        while True:
            try:
                self._pool.get_nowait().close()
            except queue.Empty:
                break

    def reset_database(self) -> None:
        """清空所有用户表，供 /admin/reset 调用。"""
        with self._init_lock, self._write_gate:
            conn = self._open()
            try:
                raw = super(TrackedConnection, conn)
                raw.execute("PRAGMA foreign_keys=OFF")
                rows = raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                for row in rows:
                    tbl = row[0].replace('"', '""')
                    raw.execute(f'DROP TABLE IF EXISTS "{tbl}"')
                conn.commit()
            finally:
                conn.close()
            reset_query_counter()
