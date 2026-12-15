# -*- coding: utf-8 -*-
"""租户级滑动窗口限流器（用于保护高频计量上报与公开查询接口）。"""
from collections import deque
import threading
import time
from typing import Deque, Dict, Tuple

from app.infra.config import PLANS, RATE_LIMIT_WINDOW_SECONDS


class SlidingWindowRateLimiter:
    def __init__(self, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS) -> None:
        self._window = window_seconds
        self._hits: Dict[str, Deque[float]] = {}
        self._last_prune = time.monotonic()
        self._lock = threading.Lock()

    def check_and_record(self, tenant_id: str, plan_code: str = "STARTER") -> Tuple[bool, int]:
        plan = PLANS.get(plan_code, PLANS["STARTER"])
        limit = int(plan.get("burst_limit_per_min", 600))
        now = time.monotonic()
        cutoff = now - self._window

        with self._lock:
            dq = self._hits.setdefault(tenant_id, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            # 定期清理窗口内已无活跃请求的租户桶，防止历史租户键无限增长
            if now - self._last_prune >= self._window:
                stale = [k for k, v in self._hits.items() if not v or v[-1] < cutoff]
                for k in stale:
                    self._hits.pop(k, None)
                self._last_prune = now
            if len(dq) >= limit:
                return False, 0
            dq.append(now)
            return True, limit - len(dq)

    def tracked_bucket_count(self) -> int:
        with self._lock:
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._last_prune = time.monotonic()


api_rate_limiter = SlidingWindowRateLimiter()
