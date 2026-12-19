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
        self._request_log: Deque[Tuple[str, str, float]] = deque(maxlen=256)
        self._lock = threading.Lock()
        self._ops = 0

    def _evict_expired_locked(self, cutoff: float) -> None:
        stale_keys = []
        for tid, dq in self._hits.items():
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                stale_keys.append(tid)
        for tid in stale_keys:
            del self._hits[tid]

    def check_and_record(self, tenant_id: str, plan_code: str = "STARTER") -> Tuple[bool, int]:
        plan = PLANS.get(plan_code, PLANS["STARTER"])
        limit = int(plan.get("burst_limit_per_min", 600))
        now = time.monotonic()
        cutoff = now - self._window

        with self._lock:
            self._ops += 1
            if self._ops % 64 == 0:
                self._evict_expired_locked(cutoff)
            dq = self._hits.get(tenant_id)
            if dq is not None:
                while dq and dq[0] < cutoff:
                    dq.popleft()
                if not dq:
                    del self._hits[tenant_id]
                    dq = None
            if dq is not None and len(dq) >= limit:
                return False, 0
            if dq is None:
                dq = deque()
                self._hits[tenant_id] = dq
            dq.append(now)
            return True, limit - len(dq)

    def tracked_bucket_count(self) -> int:
        cutoff = time.monotonic() - self._window
        with self._lock:
            self._evict_expired_locked(cutoff)
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._request_log.clear()


api_rate_limiter = SlidingWindowRateLimiter()
