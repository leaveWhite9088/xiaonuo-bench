# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。

v1.7 §4 缓存隔离与防御性拷贝：
* 缓存键必须纳入查询参数（否则 ``role=dev`` 会命中 ``role=prod`` 的旧缓存并被注入横幅）；
* ``on_mutation`` 必须在任何落盘变更后立即失效旧缓存（否则作业落盘后 15 秒内总览仍是旧状态）；
* 读出与写入的缓存值都必须深拷贝隔离，防止调用方原地修改返回字典污染缓存。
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
    def _key(endpoint: str, params: dict[str, Any] | None) -> str:
        """确定性缓存键：端点 + 规范化查询参数。"""
        try:
            blob = json.dumps(params or {}, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            blob = str(sorted((params or {}).items()))
        return f"{endpoint}?{blob}"

    def get_or_load(
        self,
        endpoint: str,
        loader: Callable[[], Any],
        *,
        params: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        key = self._key(endpoint, params)
        hit = self._store.get(key)
        if hit is not None and (now - hit[0]) < self.ttl_sec:
            return copy.deepcopy(hit[1])
        val = loader()
        self._store[key] = (now, copy.deepcopy(val))
        return copy.deepcopy(val)

    def invalidate(self, endpoint: str | None = None) -> None:
        """立即失效指定端点（或全部）缓存。"""
        if endpoint is None:
            self._store.clear()
            return
        prefix = f"{endpoint}?"
        for key in [k for k in self._store if k == endpoint or k.startswith(prefix)]:
            self._store.pop(key, None)

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后调用）。"""
        scope = str(scope or "all")
        if scope in ("all", "*"):
            self._store.clear()
            return
        self.invalidate(scope)


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
