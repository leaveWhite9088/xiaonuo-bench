# -*- coding: utf-8 -*-
"""总览与任务汇总短 TTL 查询缓存模块（prod_forensics/cache_layer.py）。

v1.7.4 热修：
- 缓存键必须纳入查询参数（确定性序列化），杜绝 role=prod 的旧缓存泄漏给 role=dev 调用方；
- on_mutation（含 record_job_result 落盘后）立即失效旧缓存，杜绝 15 秒 TTL 内读到旧状态；
- 读写缓存值均做深拷贝隔离，防调用方原地修改返回字典污染缓存（如 dev 横幅注入泄漏到下一调用方）。
"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable


def _cache_key(endpoint: str, params: dict[str, Any] | None) -> str:
    """确定性序列化参数拼入缓存键。"""
    if not params:
        return str(endpoint)
    try:
        encoded = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        encoded = repr(sorted((params or {}).items()))
    return f"{endpoint}?{encoded}"


class OverviewTTLCache:
    """用于降低总览与任务聚合接口 SQLite 读压力的内存 TTL 缓存。"""

    def __init__(self, ttl_sec: float = 15.0) -> None:
        self.ttl_sec = float(ttl_sec)
        self._store: dict[str, tuple[float, Any]] = {}

    def get_or_load(
        self,
        endpoint: str,
        loader: Callable[[], Any],
        *,
        params: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> Any:
        now = time.monotonic() if now_ts is None else float(now_ts)
        key = _cache_key(endpoint, params)
        hit = self._store.get(key)
        if hit is not None and (now - hit[0]) < self.ttl_sec:
            return copy.deepcopy(hit[1])  # 读侧深拷贝，防调用方污染缓存
        val = loader()
        self._store[key] = (now, copy.deepcopy(val))  # 写侧同样存深拷贝
        return val

    def on_mutation(self, scope: str = "all") -> None:
        """写入变更回调钩子（白名单更新、告警忽略、作业或任务状态变更后调用）。

        立即失效旧缓存：scope='all' 清空全部；否则清除键前缀命中的条目。
        """
        if scope in ("all", "*", ""):
            self._store.clear()
            return
        for key in [k for k in self._store if k.startswith(str(scope))]:
            self._store.pop(key, None)
        # 任何业务面变更均可能影响总览聚合，保守起见再全量兜底清空
        self._store.clear()
        return None


DEFAULT_OVERVIEW_CACHE = OverviewTTLCache(ttl_sec=15.0)
