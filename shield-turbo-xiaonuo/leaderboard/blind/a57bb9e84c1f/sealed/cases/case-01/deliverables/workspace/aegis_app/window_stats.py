# -*- coding: utf-8 -*-
"""实时交易滑动时间窗精确中位数统计模块（双堆懒删除，O(log W) 动态维护）。"""
from __future__ import annotations

from collections import Counter
import heapq


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算整数金额列表的精确中位数（偶数个取中间两数整除 2）。"""
    if not amounts:
        return 0
    sorted_vals = sorted(amounts)
    n = len(sorted_vals)
    mid = n // 2
    if n % 2 == 1:
        return int(sorted_vals[mid])
    return (int(sorted_vals[mid - 1]) + int(sorted_vals[mid])) // 2


class MedianDualHeap:
    """支持 O(log W) 插入、懒删除与 O(1) 精确中位数查询的双堆结构。"""

    __slots__ = ("_small", "_large", "_delayed", "_small_size", "_large_size")

    def __init__(self) -> None:
        self._small: list[int] = []  # max-heap (negated)
        self._large: list[int] = []  # min-heap
        self._delayed: Counter[int] = Counter()
        self._small_size = 0
        self._large_size = 0

    def _prune_small(self) -> None:
        while self._small:
            val = -self._small[0]
            if self._delayed[val] > 0:
                self._delayed[val] -= 1
                if self._delayed[val] == 0:
                    del self._delayed[val]
                heapq.heappop(self._small)
            else:
                break

    def _prune_large(self) -> None:
        while self._large:
            val = self._large[0]
            if self._delayed[val] > 0:
                self._delayed[val] -= 1
                if self._delayed[val] == 0:
                    del self._delayed[val]
                heapq.heappop(self._large)
            else:
                break

    def _rebalance(self) -> None:
        if self._small_size > self._large_size + 1:
            self._prune_small()
            val = -heapq.heappop(self._small)
            self._small_size -= 1
            heapq.heappush(self._large, val)
            self._large_size += 1
            self._prune_small()
        elif self._small_size < self._large_size:
            self._prune_large()
            val = heapq.heappop(self._large)
            self._large_size -= 1
            heapq.heappush(self._small, -val)
            self._small_size += 1
            self._prune_large()

    def add(self, num: int) -> None:
        if not self._small or num <= -self._small[0]:
            heapq.heappush(self._small, -num)
            self._small_size += 1
        else:
            heapq.heappush(self._large, num)
            self._large_size += 1
        self._rebalance()

    def remove(self, num: int) -> None:
        self._delayed[num] += 1
        if self._small and num <= -self._small[0]:
            self._small_size -= 1
            if num == -self._small[0]:
                self._prune_small()
        else:
            self._large_size -= 1
            if self._large and num == self._large[0]:
                self._prune_large()
        self._rebalance()

    def median(self) -> int:
        total = self._small_size + self._large_size
        if total == 0:
            return 0
        self._prune_small()
        if total % 2 == 1:
            return int(-self._small[0])
        self._prune_large()
        return (int(-self._small[0]) + int(self._large[0])) // 2
