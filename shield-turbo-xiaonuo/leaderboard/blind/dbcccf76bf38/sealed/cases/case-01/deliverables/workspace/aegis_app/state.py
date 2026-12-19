# -*- coding: utf-8 -*-
"""多租户运行时状态、写者优先读写锁、多维解耦纪元与全局锁偏序协调器。

全局锁偏序约定（严格 DAG，彻底杜绝跨层/跨池死锁）：
  Level 1（租户域内读写/排他锁）：
    - auth_rwlock / acl_rwlock / doc_rwlock / risk_lock / webhook_lock
  Level 2（租户配额池锁与令牌锁）：
    - quota_locks(...) 严格按配额池名称字典序（sorted）加锁
    - token_lock
  Level 3（SQLite 写事务锁）：
    - BEGIN IMMEDIATE（始终在所有 Python 锁之后获取，持有写事务期间严禁请求任何 Level 1/2 锁）
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
import pathlib
import threading
from typing import Any, Iterator

from .config import ENGINE_REGISTRY_MAX_STANDALONE, SEARCH_CACHE_MAX_ENTRIES


class ConflictError(Exception):
    """资源状态冲突（如重复交易主键、重复 Webhook Nonce 重放），映射为 HTTP 409。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 409


class RWLock:
    """写者优先的轻量级读写锁（支持多读者并发，防止高频混写下写者饥饿）。"""

    __slots__ = ("_cond", "_readers", "_writer", "_waiting_writers")

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


class TenantState:
    """单租户隔离运行时状态（独立锁、独立多维纪元、有界检索缓存与增量索引挂载点）。"""

    __slots__ = (
        "tenant_id",
        "auth_rwlock",
        "acl_rwlock",
        "doc_rwlock",
        "risk_lock",
        "webhook_lock",
        "token_lock",
        "_quota_guard",
        "_quota_locks",
        "auth_epoch",
        "acl_epoch",
        "doc_epoch",
        "policy_epoch",
        "sanction_epoch",
        "auth_snapshot",
        "acl_index",
        "doc_index",
        "policy_cache",
        "contagion_index",
        "account_windows",
        "search_cache_lock",
        "search_cache",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.auth_rwlock = RWLock()
        self.acl_rwlock = RWLock()
        self.doc_rwlock = RWLock()
        self.risk_lock = threading.Lock()
        self.webhook_lock = threading.Lock()
        self.token_lock = threading.Lock()
        self._quota_guard = threading.Lock()
        self._quota_locks: dict[str, threading.Lock] = {}

        # 五维完全解耦纪元：修改 doc-acl 仅递增 acl_epoch，绝不触发 doc_index 重建
        self.auth_epoch = 0
        self.acl_epoch = 0
        self.doc_epoch = 0
        self.policy_epoch = 0
        self.sanction_epoch = 0

        self.auth_snapshot: Any = None
        self.acl_index: Any = None
        self.doc_index: Any = None
        self.policy_cache: dict[str, Any] | None = None
        self.contagion_index: Any = None
        self.account_windows: dict[str, Any] = {}

        self.search_cache_lock = threading.Lock()
        self.search_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()

    def _get_quota_lock(self, quota_type: str) -> threading.Lock:
        lock = self._quota_locks.get(quota_type)
        if lock is not None:
            return lock
        with self._quota_guard:
            lock = self._quota_locks.get(quota_type)
            if lock is None:
                lock = threading.Lock()
                self._quota_locks[quota_type] = lock
            return lock

    @contextmanager
    def acquire_quota_locks(self, *quota_types: str) -> Iterator[None]:
        """按配额池名称严格字典序加锁（Level 2），彻底消除跨池双向调拨与批次告警联动死锁。"""
        ordered_names = sorted(set(quota_types))
        locks = [self._get_quota_lock(name) for name in ordered_names]
        acquired: list[threading.Lock] = []
        try:
            for lk in locks:
                lk.acquire()
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()

    def search_cache_get(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.search_cache_lock:
            val = self.search_cache.get(key)
            if val is not None:
                self.search_cache.move_to_end(key)
            return val

    def search_cache_put(self, key: tuple[Any, ...], value: dict[str, Any]) -> None:
        with self.search_cache_lock:
            self.search_cache[key] = value
            self.search_cache.move_to_end(key)
            while len(self.search_cache) > SEARCH_CACHE_MAX_ENTRIES:
                self.search_cache.popitem(last=False)

    def clear_search_cache(self) -> None:
        with self.search_cache_lock:
            self.search_cache.clear()

    def clear_all(self) -> None:
        self.auth_snapshot = None
        self.acl_index = None
        self.doc_index = None
        self.policy_cache = None
        self.contagion_index = None
        self.account_windows.clear()
        self.clear_search_cache()


class EngineContext:
    """单个数据库文件对应的网关运行时上下文（连接池 + 多租户状态注册表）。"""

    __slots__ = ("db_path", "pool", "_tenants_lock", "_tenants", "_indexes_ready")

    def __init__(self, db_path: str) -> None:
        from .db import SQLiteConnectionPool

        self.db_path = db_path
        self.pool = SQLiteConnectionPool(db_path)
        self._tenants_lock = threading.Lock()
        self._tenants: dict[str, TenantState] = {}
        self._indexes_ready = False

    def ensure_initialized(self) -> None:
        if self._indexes_ready:
            return
        with self._tenants_lock:
            if self._indexes_ready:
                return
            from .db import ensure_runtime_indexes

            with self.pool.borrow() as conn:
                ensure_runtime_indexes(conn)
            self._indexes_ready = True

    def get_existing_tenant(self, tenant_id: str) -> TenantState | None:
        return self._tenants.get(tenant_id)

    def get_tenant(self, tenant_id: str) -> TenantState:
        st = self._tenants.get(tenant_id)
        if st is not None:
            return st
        with self._tenants_lock:
            st = self._tenants.get(tenant_id)
            if st is None:
                st = TenantState(tenant_id)
                self._tenants[tenant_id] = st
            return st

    def close(self) -> None:
        with self._tenants_lock:
            for st in self._tenants.values():
                st.clear_all()
            self._tenants.clear()
            self._indexes_ready = False
        self.pool.close_all()


_REGISTRY_LOCK = threading.Lock()
_ACTIVE_ENGINES: dict[str, list[Any]] = {}  # db_path -> [EngineContext, refcount]
_STANDALONE_ENGINES: OrderedDict[str, EngineContext] = OrderedDict()


def _resolve_db_key(db_path: str | pathlib.Path) -> str:
    return str(pathlib.Path(db_path).resolve())


def acquire_engine(db_path: str | pathlib.Path) -> EngineContext:
    """由 AegisGateway 实例调用：获取或创建共享 EngineContext 并递增引用计数。"""
    key = _resolve_db_key(db_path)
    with _REGISTRY_LOCK:
        entry = _ACTIVE_ENGINES.get(key)
        if entry is not None:
            entry[1] += 1
            ctx = entry[0]
        else:
            standalone = _STANDALONE_ENGINES.pop(key, None)
            ctx = standalone if standalone is not None else EngineContext(key)
            _ACTIVE_ENGINES[key] = [ctx, 1]
    ctx.ensure_initialized()
    return ctx


def release_engine(db_path: str | pathlib.Path) -> None:
    """当 AegisGateway 关闭或垃圾回收时递减引用计数，归零后关闭连接池并释放内存。"""
    key = _resolve_db_key(db_path)
    to_close: EngineContext | None = None
    with _REGISTRY_LOCK:
        entry = _ACTIVE_ENGINES.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            del _ACTIVE_ENGINES[key]
            to_close = entry[0]
    if to_close is not None:
        to_close.close()


def get_engine(db_path: str | pathlib.Path) -> EngineContext:
    """获取指定数据库的 EngineContext（优先复用活跃网关实例，否则复用有界独立缓存）。"""
    key = _resolve_db_key(db_path)
    evicted: EngineContext | None = None
    with _REGISTRY_LOCK:
        entry = _ACTIVE_ENGINES.get(key)
        if entry is not None:
            ctx = entry[0]
        else:
            ctx = _STANDALONE_ENGINES.get(key)
            if ctx is not None:
                _STANDALONE_ENGINES.move_to_end(key)
            else:
                ctx = EngineContext(key)
                _STANDALONE_ENGINES[key] = ctx
                if len(_STANDALONE_ENGINES) > ENGINE_REGISTRY_MAX_STANDALONE:
                    _, evicted = _STANDALONE_ENGINES.popitem(last=False)
    if evicted is not None:
        evicted.close()
    ctx.ensure_initialized()
    return ctx


def notify_db_reset(db_path: str | pathlib.Path) -> None:
    """当 seed_dataset 重建数据库时清空该路径的旧连接池与缓存。"""
    key = _resolve_db_key(db_path)
    to_close: list[EngineContext] = []
    with _REGISTRY_LOCK:
        entry = _ACTIVE_ENGINES.get(key)
        if entry is not None:
            entry[0].close()
        standalone = _STANDALONE_ENGINES.pop(key, None)
        if standalone is not None:
            to_close.append(standalone)
    for ctx in to_close:
        ctx.close()
