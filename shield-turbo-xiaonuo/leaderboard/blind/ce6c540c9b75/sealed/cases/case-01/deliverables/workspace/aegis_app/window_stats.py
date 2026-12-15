# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与动态金额中位数计算模块（Fenwick 顺序统计树 O(log W)）。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from typing import Any


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算非空整数金额列表的精确中位数（偶数个元素取中间两数的整数均值 (a + b) // 2）。"""
    if not amounts:
        return 0
    ordered = sorted(amounts)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)


class WindowAccount:
    """单账户 24h 滑动窗口精确统计结构。

    使用离线金额坐标压缩 + Fenwick 计数树支持 O(log M) 精确中位数，
    并按时间有序插入序列维护窗口边界，支持任意乱序/回退时间戳的精确集合回退。
    """

    __slots__ = (
        "amount_values",
        "amount_index",
        "bit",
        "size",
        "entries",
        "inserted",
        "active",
        "cp_counts",
        "active_count",
        "active_sum",
        "cur_lo",
        "cur_hi",
        "next_seq",
    )

    def __init__(
        self,
        historical_rows: list[tuple[int, int, str]],
        batch_amounts: list[int],
    ) -> None:
        all_amounts = [row[1] for row in historical_rows]
        all_amounts.extend(batch_amounts)
        values = sorted(set(all_amounts))
        self.amount_values = values
        self.amount_index = {val: idx + 1 for idx, val in enumerate(values)}
        self.size = len(values)
        self.bit = [0] * (self.size + 1)
        entries: dict[int, tuple[int, str]] = {}
        inserted: list[tuple[int, int]] = []
        seq = 0
        for ts, amt, cp in historical_rows:
            entries[seq] = (self.amount_index[amt], cp)
            inserted.append((int(ts), seq))
            seq += 1
        inserted.sort()
        self.entries = entries
        self.inserted = inserted
        self.active: set[int] = set()
        self.cp_counts: dict[str, int] = {}
        self.active_count = 0
        self.active_sum = 0
        self.cur_lo: int | None = None
        self.cur_hi: int | None = None
        self.next_seq = seq

    def _fenwick_add(self, idx: int, delta: int) -> None:
        bit = self.bit
        size = self.size
        while idx <= size:
            bit[idx] += delta
            idx += idx & -idx

    def _activate(self, seq: int) -> None:
        if seq in self.active:
            return
        self.active.add(seq)
        amt_idx, cp = self.entries[seq]
        amt_val = self.amount_values[amt_idx - 1]
        self.active_count += 1
        self.active_sum += amt_val
        self.cp_counts[cp] = self.cp_counts.get(cp, 0) + 1
        self._fenwick_add(amt_idx, 1)

    def _deactivate(self, seq: int) -> None:
        if seq not in self.active:
            return
        self.active.discard(seq)
        amt_idx, cp = self.entries[seq]
        amt_val = self.amount_values[amt_idx - 1]
        self.active_count -= 1
        self.active_sum -= amt_val
        new_cp = self.cp_counts.get(cp, 0) - 1
        if new_cp > 0:
            self.cp_counts[cp] = new_cp
        else:
            self.cp_counts.pop(cp, None)
        self._fenwick_add(amt_idx, -1)

    def _activate_range(self, lo: int, hi: int) -> None:
        if lo > hi:
            return
        lst = self.inserted
        start = bisect_left(lst, (lo, -1))
        end = bisect_right(lst, (hi, 10**30))
        for idx in range(start, end):
            self._activate(lst[idx][1])

    def _deactivate_range(self, lo: int, hi: int) -> None:
        if lo > hi:
            return
        lst = self.inserted
        start = bisect_left(lst, (lo, -1))
        end = bisect_right(lst, (hi, 10**30))
        for idx in range(start, end):
            self._deactivate(lst[idx][1])

    def insert_entry(self, ts: int, amount: int, counterparty_id: str) -> None:
        seq = self.next_seq
        self.next_seq += 1
        self.entries[seq] = (self.amount_index[amount], counterparty_id)
        insort(self.inserted, (int(ts), seq))
        if self.cur_lo is not None and self.cur_lo <= ts <= self.cur_hi:  # type: ignore[operator]
            self._activate(seq)

    def _kth_value(self, k: int) -> int:
        bit = self.bit
        size = self.size
        idx = 0
        step = 1 << (size.bit_length() - 1)
        while step:
            nxt = idx + step
            if nxt <= size and bit[nxt] < k:
                idx = nxt
                k -= bit[nxt]
            step >>= 1
        return self.amount_values[idx]

    def median(self) -> int:
        n = self.active_count
        if n <= 0:
            return 0
        mid = n // 2
        if n % 2 == 1:
            return int(self._kth_value(mid + 1))
        a = self._kth_value(mid)
        b = self._kth_value(mid + 1)
        return int((a + b) // 2)

    def query_window(self, ts: int, amount: int, counterparty_id: str) -> tuple[int, int, int, int]:
        """插入当前交易后查询 [ts-86400, ts] 窗口统计，返回 (count, sum, unique_cps, median)。"""
        self.insert_entry(ts, amount, counterparty_id)
        lo = ts - 86400
        hi = ts
        if self.cur_lo is None:
            self._activate_range(lo, hi)
            self.cur_lo = lo
            self.cur_hi = hi
        else:
            old_lo = self.cur_lo
            old_hi = self.cur_hi
            if lo > old_lo:
                self._deactivate_range(old_lo, min(old_hi, lo - 1))
            if hi < old_hi:
                self._deactivate_range(max(old_lo, hi + 1), old_hi)
            if lo < old_lo:
                self._activate_range(lo, min(hi, old_lo - 1))
            if hi > old_hi:
                self._activate_range(max(lo, old_hi + 1), hi)
            self.cur_lo = lo
            self.cur_hi = hi
        return self.active_count, self.active_sum, len(self.cp_counts), self.median()
