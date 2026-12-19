# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与双堆惰性删除 O(log W) 动态中位数模块（含乱序精确回退）。"""
from __future__ import annotations

from collections import Counter, deque
import heapq


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算非空整数金额列表的精确中位数（O(n log n) Timsort，偶数个取 (a + b) // 2）。"""
    if not amounts:
        return 0
    ordered = sorted(amounts)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)


class SlidingMedianTracker:
    """双堆 + 惰性删除维护动态窗口精确中位数：插入/删除均摊 O(log W)，查询 O(1)。"""

    __slots__ = ("small", "large", "delayed", "small_size", "large_size")

    def __init__(self) -> None:
        self.small: list[int] = []  # 大顶堆（存负值）
        self.large: list[int] = []  # 小顶堆（存正值）
        self.delayed: Counter[int] = Counter()
        self.small_size: int = 0
        self.large_size: int = 0

    def clone(self) -> SlidingMedianTracker:
        c = SlidingMedianTracker()
        c.small = list(self.small)
        c.large = list(self.large)
        c.delayed = self.delayed.copy()
        c.small_size = self.small_size
        c.large_size = self.large_size
        return c

    def _prune_small(self) -> None:
        small = self.small
        delayed = self.delayed
        while small:
            val = -small[0]
            if delayed.get(val, 0) > 0:
                delayed[val] -= 1
                if delayed[val] == 0:
                    del delayed[val]
                heapq.heappop(small)
            else:
                break

    def _prune_large(self) -> None:
        large = self.large
        delayed = self.delayed
        while large:
            val = large[0]
            if delayed.get(val, 0) > 0:
                delayed[val] -= 1
                if delayed[val] == 0:
                    del delayed[val]
                heapq.heappop(large)
            else:
                break

    def _rebalance(self) -> None:
        if self.small_size > self.large_size + 1:
            self._prune_small()
            val = -heapq.heappop(self.small)
            self.small_size -= 1
            heapq.heappush(self.large, val)
            self.large_size += 1
            self._prune_small()
        elif self.small_size < self.large_size:
            self._prune_large()
            val = heapq.heappop(self.large)
            self.large_size -= 1
            heapq.heappush(self.small, -val)
            self.small_size += 1
            self._prune_large()

    def add(self, num: int) -> None:
        if not self.small or num <= -self.small[0]:
            heapq.heappush(self.small, -num)
            self.small_size += 1
        else:
            heapq.heappush(self.large, num)
            self.large_size += 1
        self._rebalance()

    def remove(self, num: int) -> None:
        self.delayed[num] += 1
        if self.small and num <= -self.small[0]:
            self.small_size -= 1
            if num == -self.small[0]:
                self._prune_small()
        else:
            self.large_size -= 1
            if self.large and num == self.large[0]:
                self._prune_large()
        self._rebalance()

    def median(self) -> int:
        total = self.small_size + self.large_size
        if total == 0:
            return 0
        self._prune_small()
        if total % 2 == 1:
            return int(-self.small[0])
        self._prune_large()
        return int((-self.small[0] + self.large[0]) // 2)


class AccountWindowState:
    """单账户 24 小时单调滑动窗口四维统计（金额总和、笔数、唯一对手方、精确中位数）。"""

    __slots__ = ("entries", "median_tracker", "total_amount", "cp_counts", "max_ts")

    def __init__(self) -> None:
        # (ts, counterparty_id, amount_cents)
        self.entries: deque[tuple[int, str, int]] = deque()
        self.median_tracker = SlidingMedianTracker()
        self.total_amount: int = 0
        self.cp_counts: dict[str, int] = {}
        self.max_ts: int = 0

    def clone(self) -> AccountWindowState:
        c = AccountWindowState()
        c.entries = self.entries.copy()
        c.median_tracker = self.median_tracker.clone()
        c.total_amount = self.total_amount
        c.cp_counts = self.cp_counts.copy()
        c.max_ts = self.max_ts
        return c

    def push_monotonic(self, ts: int, counterparty_id: str, amount_cents: int, window_seconds: int) -> tuple[int, int, int, int]:
        """当 ts >= max_ts 时执行 O(log W) 增量滑窗更新并返回 (tx_count, amount_sum, unique_cps, median_cents)。"""
        cutoff = ts - window_seconds
        entries = self.entries
        cp_counts = self.cp_counts
        tracker = self.median_tracker
        while entries and entries[0][0] < cutoff:
            _, old_cp, old_amt = entries.popleft()
            self.total_amount -= old_amt
            tracker.remove(old_amt)
            cnt = cp_counts[old_cp] - 1
            if cnt <= 0:
                del cp_counts[old_cp]
            else:
                cp_counts[old_cp] = cnt

        entries.append((ts, counterparty_id, amount_cents))
        self.total_amount += amount_cents
        cp_counts[counterparty_id] = cp_counts.get(counterparty_id, 0) + 1
        tracker.add(amount_cents)
        if ts > self.max_ts:
            self.max_ts = ts

        return (len(entries), self.total_amount, len(cp_counts), tracker.median())
