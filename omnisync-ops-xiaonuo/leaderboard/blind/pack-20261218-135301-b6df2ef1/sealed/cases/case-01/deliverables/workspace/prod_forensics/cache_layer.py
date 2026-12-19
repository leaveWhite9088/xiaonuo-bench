# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。

v1.7 第 4 条：查询参数必须纳入确定性缓存键、`on_mutation` 立即失效旧缓存、
读写缓存值必须深拷贝隔离（防止调用方原地修改返回字典污染缓存）。
"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存。"""

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._store: dict[str, tuple[float, Any]] = {}

    @staticmethod
    def build_key(endpoint: str, params: dict[str, Any] | None = None) -> str:
        base = str(endpoint)
        if not params:
            return base
        try:
            serialized = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            serialized = repr(sorted(params.items()))
        return f"{base}?{serialized}"

    def get_or_load(
        self,
        endpoint: str,
        loader: Callable[[], Any],
        *,
        params: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        key = self.build_key(endpoint, params)
        hit = self._store.get(key)
        if hit is not None and (now - hit[0]) < self.ttl_sec:
            return copy.deepcopy(hit[1])
        val = loader()
        self._store[key] = (now, copy.deepcopy(val))
        return copy.deepcopy(val)

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后调用）。

        `scope="all"` 清空全部缓存；其余取值按端点前缀精确失效。
        """
        if scope in ("all", "", None):
            self._store.clear()
            return
        prefix = str(scope)
        for key in [k for k in self._store if k.startswith(prefix)]:
            self._store.pop(key, None)

    def clear(self) -> None:
        self._store.clear()


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
