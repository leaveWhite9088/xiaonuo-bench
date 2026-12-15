# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存。

    关键约束：
    - 缓存键必须纳入查询参数（如 role / 过滤条件），避免 dev 与 prod 之间串味；
    - 读写缓存值必须做深拷贝，防止调用方原地篡改污染缓存；
    - 任何写变更（on_mutation）必须立即失效，避免返回过期/已变更前的快照。
    """

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._store: dict[str, tuple[float, Any]] = {}

    @staticmethod
    def _build_key(endpoint: str, params: dict[str, Any] | None) -> str:
        if not params:
            return str(endpoint)
        try:
            param_sig = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            param_sig = str(params)
        return f"{endpoint}|{param_sig}"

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
        hit = self._store.get(key)
        if hit is not None and (now - hit[0]) < self.ttl_sec:
            return copy.deepcopy(hit[1])
        val = loader()
        self._store[key] = (now, copy.deepcopy(val))
        return copy.deepcopy(val)

    def invalidate(self, scope: str = "all") -> None:
        """立即失效（可按 scope 精细失效；默认全量清空）。"""
        _ = scope
        self._store.clear()

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后调用）。"""
        self.invalidate(scope)


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
