# -*- coding: utf-8 -*-
"""进程内按数据库与租户解耦的轻量运行时状态、多维纪元与细粒度锁管理器。"""
from __future__ import annotations

import pathlib
import threading
from typing import Any


class TenantState:
    """单个租户的独立多维纪元与细粒度锁（纪元彼此彻底解耦，绝不连带清空）。"""

    __slots__ = (
        "doc_epoch",
        "acl_epoch",
        "auth_epoch",
        "policy_epoch",
        "sanction_epoch",
        "risk_lock",
        "doc_lock",
        "acl_lock",
        "auth_lock",
        "policy_lock",
        "sanction_lock",
        "doc_index",
        "acl_cache",
        "auth_cache",
        "policy_cache",
        "sanction_cache",
        "risk_runtime",
    )

    def __init__(self) -> None:
        self.doc_epoch: int = 0
        self.acl_epoch: int = 0
        self.auth_epoch: int = 0
        self.policy_epoch: int = 0
        self.sanction_epoch: int = 0

        self.risk_lock = threading.RLock()
        self.doc_lock = threading.RLock()
        self.acl_lock = threading.RLock()
        self.auth_lock = threading.RLock()
        self.policy_lock = threading.RLock()
        self.sanction_lock = threading.RLock()

        self.doc_index: Any = None
        self.acl_cache: Any = None
        self.auth_cache: Any = None
        self.policy_cache: Any = None
        self.sanction_cache: Any = None
        self.risk_runtime: Any = None


class DatabaseState:
    """单个 SQLite 数据库路径对应的运行时状态容器。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._tenants: dict[str, TenantState] = {}

    def tenant(self, tenant_id: str) -> TenantState:
        ts = self._tenants.get(tenant_id)
        if ts is not None:
            return ts
        with self._lock:
            ts = self._tenants.get(tenant_id)
            if ts is None:
                ts = TenantState()
                self._tenants[tenant_id] = ts
            return ts


_STATES_LOCK = threading.Lock()
_STATES: dict[str, DatabaseState] = {}


def normalize_db_path(db_path: str | pathlib.Path) -> str:
    return str(pathlib.Path(db_path).resolve())


def get_db_state(db_path: str | pathlib.Path) -> DatabaseState:
    key = normalize_db_path(db_path)
    st = _STATES.get(key)
    if st is not None:
        return st
    with _STATES_LOCK:
        st = _STATES.get(key)
        if st is None:
            st = DatabaseState(key)
            _STATES[key] = st
        return st


def get_tenant_state(db_path: str | pathlib.Path, tenant_id: str) -> TenantState:
    return get_db_state(db_path).tenant(tenant_id)


def reset_db_state(db_path: str | pathlib.Path) -> None:
    key = normalize_db_path(db_path)
    with _STATES_LOCK:
        _STATES.pop(key, None)
