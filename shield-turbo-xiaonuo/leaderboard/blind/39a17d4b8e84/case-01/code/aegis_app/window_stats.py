# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与 O(log W) 双堆动态中位数模块（支持乱序时间戳回退）。"""
from __future__ import annotations

from collections import deque
import heapq

from .config import SLIDING_WINDOW_SECONDS


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算非空整数金额列表的精确中位数（偶数个元素取中间两数的整数均值 (a + b) // 2）。"""
    if not amounts:
        return 0
    ordered = sorted(amounts)
    n = len(ordered)
    mid = n // 2
    if n & 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)


class DualHeapMedian:
    """基于大小双堆与懒删除的精确动态中位数容器（均摊 O(log W) 增删、O(1) 查询）。"""

    __slots__ = ("low", "high", "low_sz", "high_sz", "delayed")

    def __init__(self) -> None:
        self.low: list[int] = []  # max-heap via negation
        self.high: list[int] = []  # min-heap
        self.low_sz: int = 0
        self.high_sz: int = 0
        self.delayed: dict[int, int] = {}

    def _prune_low(self) -> None:
        low = self.low
        delayed = self.delayed
        while low:
            val = -low[0]
            cnt = delayed.get(val, 0)
            if cnt > 0:
                if cnt == 1:
                    del delayed[val]
                else:
                    delayed[val] = cnt - 1
                heapq.heappop(low)
            else:
                break

    def _prune_high(self) -> None:
        high = self.high
        delayed = self.delayed
        while high:
            val = high[0]
            cnt = delayed.get(val, 0)
            if cnt > 0:
                if cnt == 1:
                    del delayed[val]
                else:
                    delayed[val] = cnt - 1
                heapq.heappop(high)
            else:
                break

    def _rebalance(self) -> None:
        if self.low_sz > self.high_sz + 1:
            self._prune_low()
            val = -heapq.heappop(self.low)
            self.low_sz -= 1
            heapq.heappush(self.high, val)
            self.high_sz += 1
            self._prune_low()
        elif self.low_sz < self.high_sz:
            self._prune_high()
            val = heapq.heappop(self.high)
            self.high_sz -= 1
            heapq.heappush(self.low, -val)
            self.low_sz += 1
            self._prune_high()

    def _compact_if_needed(self) -> None:
        live_total = self.low_sz + self.high_sz
        heap_total = len(self.low) + len(self.high)
        if heap_total <= 64 or heap_total <= 2 * live_total + 64:
            return
        d = self.delayed
        live: list[int] = []
        for neg_v in self.low:
            v = -neg_v
            c = d.get(v, 0)
            if c > 0:
                if c == 1:
                    del d[v]
                else:
                    d[v] = c - 1
            else:
                live.append(v)
        for v in self.high:
            c = d.get(v, 0)
            if c > 0:
                if c == 1:
                    del d[v]
                else:
                    d[v] = c - 1
            else:
                live.append(v)
        live.sort()
        mid = (len(live) + 1) // 2
        self.low = [-x for x in live[:mid]]
        heapq.heapify(self.low)
        self.high = live[mid:]
        heapq.heapify(self.high)
        self.low_sz = len(self.low)
        self.high_sz = len(self.high)

    def add(self, val: int) -> None:
        self._prune_low()
        if self.low_sz == 0 or val <= -self.low[0]:
            heapq.heappush(self.low, -val)
            self.low_sz += 1
        else:
            heapq.heappush(self.high, val)
            self.high_sz += 1
        self._rebalance()

    def remove(self, val: int) -> None:
        self._prune_low()
        if self.low and val <= -self.low[0]:
            self.low_sz -= 1
            self.delayed[val] = self.delayed.get(val, 0) + 1
            self._prune_low()
        else:
            self.high_sz -= 1
            self.delayed[val] = self.delayed.get(val, 0) + 1
            self._prune_high()
        self._rebalance()
        self._compact_if_needed()

    def median(self) -> int:
        if self.low_sz + self.high_sz == 0:
            return 0
        self._prune_low()
        if self.low_sz > self.high_sz:
            return int(-self.low[0])
        self._prune_high()
        return int((-self.low[0] + self.high[0]) // 2)

    def __len__(self) -> int:
        return self.low_sz + self.high_sz

    def clone(self) -> DualHeapMedian:
        cp = DualHeapMedian()
        cp.low = list(self.low)
        cp.high = list(self.high)
        cp.low_sz = self.low_sz
        cp.high_sz = self.high_sz
        cp.delayed = dict(self.delayed)
        return cp


class AccountWindow:
    """单账户 24 小时单调滑动窗口状态（含精确总笔数、总额、唯一对手方与双堆中位数）。"""

    __slots__ = ("entries", "amount_sum", "cp_counts", "median_heap", "max_ts")

    def __init__(self) -> None:
        self.entries: deque[tuple[int, int, str]] = deque()
        self.amount_sum: int = 0
        self.cp_counts: dict[str, int] = {}
        self.median_heap: DualHeapMedian = DualHeapMedian()
        self.max_ts: int = 0

    def evict_before(self, min_ts: int) -> None:
        entries = self.entries
        cp_counts = self.cp_counts
        mheap = self.median_heap
        while entries and entries[0][0] < min_ts:
            _, old_amt, old_cp = entries.popleft()
            self.amount_sum -= old_amt
            cnt = cp_counts[old_cp]
            if cnt == 1:
                del cp_counts[old_cp]
            else:
                cp_counts[old_cp] = cnt - 1
            mheap.remove(old_amt)

    def push_monotonic(self, ts: int, amount_cents: int, counterparty_id: str) -> tuple[int, int, int, int]:
        if ts < self.max_ts:
            raise ValueError("Out-of-order timestamp cannot use monotonic push")
        self.evict_before(ts - SLIDING_WINDOW_SECONDS)
        self.entries.append((ts, amount_cents, counterparty_id))
        self.amount_sum += amount_cents
        self.cp_counts[counterparty_id] = self.cp_counts.get(counterparty_id, 0) + 1
        self.median_heap.add(amount_cents)
        self.max_ts = ts
        return len(self.entries), self.amount_sum, len(self.cp_counts), self.median_heap.median()

    def build_from_sorted(self, rows: list[tuple[int, int, str]]) -> None:
        """从已按 ts ASC 排好的历史记录构建窗口（调用方应保证 rows 已过滤至 [max_ts-86400, max_ts]）。"""
        self.entries.clear()
        self.cp_counts.clear()
        self.amount_sum = 0
        self.median_heap = DualHeapMedian()
        self.max_ts = 0
        if not rows:
            return
        max_ts = rows[-1][0]
        win_start = max_ts - SLIDING_WINDOW_SECONDS
        for r_ts, r_amt, r_cp in rows:
            if r_ts >= win_start:
                self.entries.append((r_ts, r_amt, r_cp))
                self.amount_sum += r_amt
                self.cp_counts[r_cp] = self.cp_counts.get(r_cp, 0) + 1
                self.median_heap.add(r_amt)
        self.max_ts = max_ts

    def stats_for_exact_slice(
        self,
        ts: int,
        amount_cents: int,
        counterparty_id: str,
        extra_pending: list[tuple[int, int, str]] | None = None,
    ) -> tuple[int, int, int, int] | None:
        """当乱序 ts 仍落在当前已保留窗口覆盖范围内时，直接从内存切片精确计算；否则返回 None 触发 SQL 回退。"""
        win_start = ts - SLIDING_WINDOW_SECONDS
        if self.entries and win_start < self.entries[0][0]:
            return None
        cnt = 1
        amt_sum = amount_cents
        cps: set[str] = {counterparty_id}
        amts: list[int] = [amount_cents]
        for r_ts, r_amt, r_cp in self.entries:
            if win_start <= r_ts <= ts:
                cnt += 1
                amt_sum += r_amt
                cps.add(r_cp)
                amts.append(r_amt)
        if extra_pending:
            for p_ts, p_amt, p_cp in extra_pending:
                if win_start <= p_ts <= ts:
                    cnt += 1
                    amt_sum += p_amt
                    cps.add(p_cp)
                    amts.append(p_amt)
        return cnt, amt_sum, len(cps), compute_exact_median_cents(amts)
