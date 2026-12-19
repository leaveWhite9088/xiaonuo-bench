# -*- coding: utf-8 -*-
"""租户级滑动窗口限流器（用于保护高频计量上报与公开查询接口）。"""
from collections import deque
import threading
import time
from typing import Deque, Dict, Tuple

from app.infra.config import PLANS, RATE_LIMIT_WINDOW_SECONDS


class SlidingWindowRateLimiter:
    def __init__(self, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS, max_buckets: int = 1024) -> None:
        self._window = window_seconds
        self._max_buckets = max(16, int(max_buckets))
        self._hits: Dict[str, Deque[float]] = {}
        self._request_log: list = []
        self._lock = threading.Lock()

    def check_and_record(self, tenant_id: str, plan_code: str = "STARTER") -> Tuple[bool, int]:
        plan = PLANS.get(plan_code, PLANS["STARTER"])
        limit = int(plan.get("burst_limit_per_min", 600))
        now = time.monotonic()
        cutoff = now - self._window

        with self._lock:
            # 周期性清理全量过期桶，防止短生命周期租户 key 与轨迹日志无限堆积导致内存泄漏
            expired_keys = []
            for k, bucket in self._hits.items():
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket and k != tenant_id:
                    expired_keys.append(k)
            for k in expired_keys:
                del self._hits[k]

            while len(self._hits) >= self._max_buckets and tenant_id not in self._hits:
                oldest_key = next(iter(self._hits))
                del self._hits[oldest_key]

            dq = self._hits.setdefault(tenant_id, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False, 0
            dq.append(now)
            return True, limit - len(dq)

    def tracked_bucket_count(self) -> int:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            expired_keys = []
            for k, bucket in self._hits.items():
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    expired_keys.append(k)
            for k in expired_keys:
                del self._hits[k]
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._request_log.clear()


api_rate_limiter = SlidingWindowRateLimiter()
