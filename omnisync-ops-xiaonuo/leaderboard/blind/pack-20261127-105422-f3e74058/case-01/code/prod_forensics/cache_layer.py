# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。"""
from __future__ import annotations

from copy import deepcopy
import json
import threading
import time
from typing import Any, Callable


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存。"""

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()

    def get_or_load(self, endpoint: str, loader: Callable[[], Any], *,
                    params: dict[str, Any] | None = None, now_ts: float | None = None) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        encoded = json.dumps(params or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        key = f"{endpoint}?{encoded}"
        with self._lock:
            hit = self._store.get(key)
            if hit is not None and (now - hit[0]) < self.ttl_sec:
                return deepcopy(hit[1])
            val = loader()
            self._store[key] = (now, deepcopy(val))
            return deepcopy(val)

    def on_mutation(self, scope: str = "all") -> None:
        with self._lock:
            self._store.clear()


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
