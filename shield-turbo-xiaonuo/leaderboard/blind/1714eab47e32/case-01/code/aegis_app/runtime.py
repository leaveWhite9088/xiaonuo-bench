# -*- coding: utf-8 -*-
"""租户级多维解耦纪元、全局统一无死锁锁偏序与严格类型守卫运行时中心。"""
from __future__ import annotations

import contextlib
import math
import pathlib
import threading
from typing import Any, Iterator

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


def strict_int(
    value: Any,
    *,
    field_name: str = "value",
    min_val: int = INT64_MIN,
    max_val: int = INT64_MAX,
) -> int:
    """严格 64 位整数校验：拒绝 bool、float、NaN/Inf、空串及超 64 位边界值。"""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not bool")
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or not value.is_integer():
            raise ValueError(f"{field_name} must be a finite integer")
        raise ValueError(f"{field_name} must be an integer, not float")
    if isinstance(value, int):
        iv = value
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{field_name} must be a valid integer")
        try:
            iv = int(s, 10)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a valid integer") from exc
    else:
        raise ValueError(f"{field_name} must be an integer")

    if iv < min_val or iv > max_val:
        raise ValueError(f"{field_name} out of allowed integer bounds")
    return iv


def strict_bool(value: Any, *, field_name: str = "value") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{field_name} must be a boolean")


class TenantRuntime:
    """单租户细粒度并发控制与多维解耦纪元状态容器。

    全局统一无死锁锁偏序（DAG）：
      Level 1: tx_lock（交易批次评估、滑窗与传染图内存态）
      Level 2: quota_locks[quota_type]（按 quota_type 字典序升序获取）
      Level 3: SQLite BEGIN IMMEDIATE 写事务
    绝不在 SQLite 事务内反向申请 Python 锁，彻底杜绝跨层/双向死锁。
    """

    __slots__ = (
        "db_key",
        "tenant_id",
        "doc_epoch",
        "acl_epoch",
        "perm_epoch",
        "policy_epoch",
        "sanction_epoch",
        "tx_lock",
        "doc_lock",
        "meta_lock",
        "_quota_locks_guard",
        "_quota_locks",
        "doc_index",
        "acl_cache",
        "perm_cache",
        "policy_cache",
        "sanction_cache",
        "window_state",
        "contagion_state",
    )

    def __init__(self, db_key: str, tenant_id: str) -> None:
        self.db_key = db_key
        self.tenant_id = tenant_id
        self.doc_epoch: int = 1
        self.acl_epoch: int = 1
        self.perm_epoch: int = 1
        self.policy_epoch: int = 1
        self.sanction_epoch: int = 1

        self.tx_lock = threading.RLock()
        self.doc_lock = threading.RLock()
        self.meta_lock = threading.RLock()
        self._quota_locks_guard = threading.Lock()
        self._quota_locks: dict[str, threading.Lock] = {}

        self.doc_index: Any = None
        self.acl_cache: Any = None
        self.perm_cache: Any = None
        self.policy_cache: Any = None
        self.sanction_cache: Any = None
        self.window_state: Any = None
        self.contagion_state: Any = None

    def _get_quota_lock(self, quota_type: str) -> threading.Lock:
        with self._quota_locks_guard:
            lk = self._quota_locks.get(quota_type)
            if lk is None:
                lk = threading.Lock()
                self._quota_locks[quota_type] = lk
            return lk

    @contextlib.contextmanager
    def acquire_quota_locks(self, *quota_types: str) -> Iterator[None]:
        """按严格字典序获取一个或多个配额池锁，保证双向调拨与联动扣减零死锁。"""
        ordered = sorted({qt for qt in quota_types if qt})
        locks = [self._get_quota_lock(qt) for qt in ordered]
        acquired: list[threading.Lock] = []
        try:
            for lk in locks:
                lk.acquire()
                acquired.append(lk)
            yield
        finally:
            for lk in reversed(acquired):
                lk.release()

    def bump_doc_epoch(self) -> int:
        with self.doc_lock:
            self.doc_epoch += 1
            return self.doc_epoch

    def bump_acl_epoch(self) -> int:
        with self.meta_lock:
            self.acl_epoch += 1
            self.acl_cache = None
            return self.acl_epoch

    def bump_perm_epoch(self) -> int:
        with self.meta_lock:
            self.perm_epoch += 1
            self.perm_cache = None
            return self.perm_epoch

    def bump_policy_epoch(self) -> int:
        with self.meta_lock:
            self.policy_epoch += 1
            self.policy_cache = None
            return self.policy_epoch

    def bump_sanction_epoch(self) -> int:
        with self.meta_lock:
            self.sanction_epoch += 1
            self.sanction_cache = None
            return self.sanction_epoch


_REGISTRY_LOCK = threading.Lock()
_TENANT_RUNTIMES: dict[tuple[str, str], TenantRuntime] = {}
_MAX_TENANT_RUNTIMES = 64


def get_tenant_runtime(db_path: str | pathlib.Path, tenant_id: str) -> TenantRuntime:
    db_key = str(pathlib.Path(db_path).resolve())
    key = (db_key, tenant_id)
    with _REGISTRY_LOCK:
        rt = _TENANT_RUNTIMES.get(key)
        if rt is None:
            if len(_TENANT_RUNTIMES) >= _MAX_TENANT_RUNTIMES:
                oldest = next(iter(_TENANT_RUNTIMES))
                _TENANT_RUNTIMES.pop(oldest, None)
            rt = TenantRuntime(db_key, tenant_id)
            _TENANT_RUNTIMES[key] = rt
        return rt
