# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。"""
from __future__ import annotations

import copy
import json
import threading
import time
from typing import Any, Callable


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存（含参数化键隔离、变更失效与深拷贝防污染）。"""

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _build_key(endpoint: str, params: dict[str, Any] | None) -> str:
        base = str(endpoint)
        if not params:
            return base
        canonical = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
        return f"{base}?{canonical}"

    def get_or_load(
        self,
        endpoint: str,
        loader: Callable[[], Any],
        *,
        params: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        key = self._build_key(endpoint, params)
        with self._lock:
            hit = self._store.get(key)
            if hit is not None and (now - hit[0]) < self.ttl_sec:
                return copy.deepcopy(hit[1])
        val = loader()
        stored_copy = copy.deepcopy(val)
        with self._lock:
            self._store[key] = (now, stored_copy)
        return copy.deepcopy(stored_copy)

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后立即清空缓存）。"""
        with self._lock:
            if not scope or scope == "all":
                self._store.clear()
            else:
                to_del = [k for k in self._store if k.startswith(str(scope))]
                if to_del:
                    for k in to_del:
                        self._store.pop(k, None)
                else:
                    self._store.clear()


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
