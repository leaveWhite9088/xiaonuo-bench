# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。"""
from __future__ import annotations

import copy
import json
import threading
import time
from typing import Any, Callable


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存。

    保障：
    1. 缓存键包含 endpoint 与规范化后的 params（按 role/筛选条件隔离）。
    2. 写入与读取均做深拷贝防御性隔离，防止调用方原地修改污染缓存。
    3. on_mutation 立即失效缓存，杜绝作业或状态变更后的陈旧读取。
    """

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._lock = threading.RLock()
        self._store: dict[str, tuple[float, Any]] = {}

    @staticmethod
    def _make_key(endpoint: str, params: dict[str, Any] | None) -> str:
        norm_params = json.dumps(params or {}, sort_keys=True, ensure_ascii=False, default=str)
        return f"{endpoint}::{norm_params}"

    def get_or_load(
        self,
        endpoint: str,
        loader: Callable[[], Any],
        *,
        params: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        key = self._make_key(str(endpoint), params)
        with self._lock:
            hit = self._store.get(key)
            if hit is not None and (now - hit[0]) < self.ttl_sec:
                return copy.deepcopy(hit[1])
        val = loader()
        stored = copy.deepcopy(val)
        with self._lock:
            self._store[key] = (now, stored)
        return copy.deepcopy(stored)

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后立即失效缓存）。"""
        _ = scope
        with self._lock:
            self._store.clear()


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
