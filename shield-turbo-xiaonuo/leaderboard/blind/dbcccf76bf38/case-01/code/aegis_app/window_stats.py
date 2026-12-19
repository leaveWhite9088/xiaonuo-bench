# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计、双堆惰性删除 O(log W) 动态中位数与乱序时间戳精确回退模块。"""
from __future__ import annotations

import bisect
from collections import deque
import heapq
from typing import Any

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


class LazyMedianHeap:
    """双堆惰性删除精确动态中位数维护器（add/remove 均摊 O(log W)，median 查询 O(1)，含自动压缩防墓碑膨胀）。"""

    __slots__ = ("low", "high", "delayed", "low_size", "high_size")

    def __init__(self) -> None:
        self.low: list[int] = []   # 大根堆（存 -val）
        self.high: list[int] = []  # 小根堆（存 +val）
        self.delayed: dict[int, int] = {}
        self.low_size = 0
        self.high_size = 0

    def _prune_low(self) -> None:
        low = self.low
        delayed = self.delayed
        while low:
            top = -low[0]
            cnt = delayed.get(top)
            if cnt:
                heapq.heappop(low)
                if cnt == 1:
                    del delayed[top]
                else:
                    delayed[top] = cnt - 1
            else:
                break

    def _prune_high(self) -> None:
        high = self.high
        delayed = self.delayed
        while high:
            top = high[0]
            cnt = delayed.get(top)
            if cnt:
                heapq.heappop(high)
                if cnt == 1:
                    del delayed[top]
                else:
                    delayed[top] = cnt - 1
            else:
                break

    def _rebalance(self) -> None:
        if self.low_size > self.high_size + 1:
            self._prune_low()
            val = -heapq.heappop(self.low)
            heapq.heappush(self.high, val)
            self.low_size -= 1
            self.high_size += 1
            self._prune_low()
        elif self.low_size < self.high_size:
            self._prune_high()
            val = heapq.heappop(self.high)
            heapq.heappush(self.low, -val)
            self.high_size -= 1
            self.low_size += 1
            self._prune_high()

    def _maybe_compact(self) -> None:
        live = self.low_size + self.high_size
        if live == 0:
            self.low.clear()
            self.high.clear()
            self.delayed.clear()
            return
        if len(self.low) + len(self.high) > (live << 2) + 64:
            rem_delayed = dict(self.delayed)
            active_vals: list[int] = []
            for neg_v in self.low:
                v = -neg_v
                c = rem_delayed.get(v)
                if c:
                    if c == 1:
                        del rem_delayed[v]
                    else:
                        rem_delayed[v] = c - 1
                else:
                    active_vals.append(v)
            for v in self.high:
                c = rem_delayed.get(v)
                if c:
                    if c == 1:
                        del rem_delayed[v]
                    else:
                        rem_delayed[v] = c - 1
                else:
                    active_vals.append(v)
            active_vals.sort()
            split = (len(active_vals) + 1) // 2
            self.low = [-v for v in active_vals[:split]]
            self.high = list(active_vals[split:])
            heapq.heapify(self.low)
            heapq.heapify(self.high)
            self.delayed.clear()
            self.low_size = len(self.low)
            self.high_size = len(self.high)

    def add(self, val: int) -> None:
        self._prune_low()
        if not self.low or val <= -self.low[0]:
            heapq.heappush(self.low, -val)
            self.low_size += 1
        else:
            heapq.heappush(self.high, val)
            self.high_size += 1
        self._rebalance()

    def remove(self, val: int) -> None:
        self._prune_low()
        if self.low and val <= -self.low[0]:
            self.low_size -= 1
            if val == -self.low[0]:
                heapq.heappop(self.low)
                self._prune_low()
            else:
                self.delayed[val] = self.delayed.get(val, 0) + 1
        else:
            self.high_size -= 1
            self._prune_high()
            if self.high and val == self.high[0]:
                heapq.heappop(self.high)
                self._prune_high()
            else:
                self.delayed[val] = self.delayed.get(val, 0) + 1
        self._rebalance()
        self._maybe_compact()

    def median(self) -> int:
        total = self.low_size + self.high_size
        if total == 0:
            return 0
        self._prune_low()
        if total & 1:
            return int(-self.low[0])
        self._prune_high()
        return int((-self.low[0] + self.high[0]) // 2)


class WindowUndoRecord:
    """批次评估期间单笔滑窗变更的精确可逆撤销记录，支撑失败批次零内存污染回滚。"""

    __slots__ = (
        "window",
        "prev_max_ts",
        "evicted",
        "added_item",
        "inserted_into_active",
        "out_of_order_idx",
    )

    def __init__(
        self,
        window: AccountSlidingWindow,
        prev_max_ts: int,
        evicted: list[tuple[int, int, str]],
        added_item: tuple[int, int, str],
        inserted_into_active: bool,
        out_of_order_idx: int = -1,
    ) -> None:
        self.window = window
        self.prev_max_ts = prev_max_ts
        self.evicted = evicted
        self.added_item = added_item
        self.inserted_into_active = inserted_into_active
        self.out_of_order_idx = out_of_order_idx


class AccountSlidingWindow:
    """单账户 24 小时四维滑窗维护器（顺序流 O(log W)，乱序时间戳自动回退索引 SQL 精确求解）。"""

    __slots__ = (
        "active_deque",
        "active_count",
        "active_sum",
        "cp_counts",
        "median_heap",
        "max_seen_ts",
    )

    def __init__(self) -> None:
        self.active_deque: deque[tuple[int, int, str]] = deque()
        self.active_count = 0
        self.active_sum = 0
        self.cp_counts: dict[str, int] = {}
        self.median_heap = LazyMedianHeap()
        self.max_seen_ts = -1

    @classmethod
    def load_from_conn(cls, conn: Any, tenant_id: str, account_id: str) -> AccountSlidingWindow:
        win = cls()
        max_row = conn.execute(
            "SELECT MAX(ts) AS max_ts FROM transactions WHERE tenant_id = ? AND account_id = ?",
            (tenant_id, account_id),
        ).fetchone()
        if not max_row or max_row["max_ts"] is None:
            return win
        max_ts = int(max_row["max_ts"])
        win.max_seen_ts = max_ts
        cutoff = max_ts - SLIDING_WINDOW_SECONDS
        rows = conn.execute(
            "SELECT ts, amount_cents, counterparty_id FROM transactions "
            "WHERE tenant_id = ? AND account_id = ? AND ts >= ? ORDER BY ts ASC",
            (tenant_id, account_id, cutoff),
        ).fetchall()
        for r in rows:
            r_ts = int(r["ts"])
            r_amt = int(r["amount_cents"])
            r_cp = str(r["counterparty_id"])
            win.active_deque.append((r_ts, r_amt, r_cp))
            win.active_count += 1
            win.active_sum += r_amt
            win.cp_counts[r_cp] = win.cp_counts.get(r_cp, 0) + 1
            win.median_heap.add(r_amt)
        return win

    def evaluate_and_stage(
        self,
        conn: Any,
        tenant_id: str,
        account_id: str,
        counterparty_id: str,
        amount_cents: int,
        ts: int,
    ) -> tuple[int, int, int, int, WindowUndoRecord]:
        """计算含本笔交易在内的四维滑窗指标并暂存内存更新，返回 (count, sum, unique_cps, median, undo_record)。"""
        prev_max_ts = self.max_seen_ts
        item = (ts, amount_cents, counterparty_id)

        if ts >= prev_max_ts:
            # 单调递增快速路径：O(log W) 逐出过期元素 + 插入当前交易
            win_start = ts - SLIDING_WINDOW_SECONDS
            evicted: list[tuple[int, int, str]] = []
            dq = self.active_deque
            cp_map = self.cp_counts
            mheap = self.median_heap

            while dq and dq[0][0] < win_start:
                e_item = dq.popleft()
                evicted.append(e_item)
                self.active_count -= 1
                self.active_sum -= e_item[1]
                e_cp = e_item[2]
                c_left = cp_map[e_cp] - 1
                if c_left == 0:
                    del cp_map[e_cp]
                else:
                    cp_map[e_cp] = c_left
                mheap.remove(e_item[1])

            dq.append(item)
            self.active_count += 1
            self.active_sum += amount_cents
            cp_map[counterparty_id] = cp_map.get(counterparty_id, 0) + 1
            mheap.add(amount_cents)
            self.max_seen_ts = ts

            undo = WindowUndoRecord(
                window=self,
                prev_max_ts=prev_max_ts,
                evicted=evicted,
                added_item=item,
                inserted_into_active=True,
                out_of_order_idx=-1,
            )
            return (
                self.active_count,
                self.active_sum,
                len(cp_map),
                mheap.median(),
                undo,
            )

        # 乱序时间戳精确回退路径（ts < max_seen_ts）：
        # 依托 (tenant_id, account_id, ts) 复合索引直接精确查询 [ts - 86400, ts] 区间（含同批已写入同事务的先序交易）
        win_start = ts - SLIDING_WINDOW_SECONDS
        hist_rows = conn.execute(
            "SELECT amount_cents, counterparty_id FROM transactions "
            "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ?",
            (tenant_id, account_id, win_start, ts),
        ).fetchall()

        win_tx_count = 1
        win_amount_cents = amount_cents
        amounts: list[int] = [amount_cents]
        cp_set: set[str] = {counterparty_id}
        for hr in hist_rows:
            h_amt = int(hr["amount_cents"])
            win_tx_count += 1
            win_amount_cents += h_amt
            amounts.append(h_amt)
            cp_set.add(str(hr["counterparty_id"]))
        win_median = compute_exact_median_cents(amounts)

        # 若该乱序交易仍处于当前最新活跃窗口 [max_seen_ts - 86400, max_seen_ts] 内，则按 ts 有序补插进滑窗以服务后续单调请求
        if ts >= prev_max_ts - SLIDING_WINDOW_SECONDS:
            ordered_list = list(self.active_deque)
            ins_idx = bisect.bisect_right([x[0] for x in ordered_list], ts)
            ordered_list.insert(ins_idx, item)
            self.active_deque = deque(ordered_list)
            self.active_count += 1
            self.active_sum += amount_cents
            self.cp_counts[counterparty_id] = self.cp_counts.get(counterparty_id, 0) + 1
            self.median_heap.add(amount_cents)
            undo = WindowUndoRecord(
                window=self,
                prev_max_ts=prev_max_ts,
                evicted=[],
                added_item=item,
                inserted_into_active=True,
                out_of_order_idx=ins_idx,
            )
        else:
            undo = WindowUndoRecord(
                window=self,
                prev_max_ts=prev_max_ts,
                evicted=[],
                added_item=item,
                inserted_into_active=False,
                out_of_order_idx=-1,
            )

        return win_tx_count, win_amount_cents, len(cp_set), win_median, undo

    def rollback_stage(self, record: WindowUndoRecord) -> None:
        """按逆序精确撤销暂存的滑窗状态变更（包括复原所有已逐出项与中位数双堆）。"""
        cp_map = self.cp_counts
        mheap = self.median_heap

        if record.inserted_into_active:
            _, add_amt, add_cp = record.added_item
            if record.out_of_order_idx == -1:
                self.active_deque.pop()
            else:
                del self.active_deque[record.out_of_order_idx]
            self.active_count -= 1
            self.active_sum -= add_amt
            c_left = cp_map[add_cp] - 1
            if c_left == 0:
                del cp_map[add_cp]
            else:
                cp_map[add_cp] = c_left
            mheap.remove(add_amt)

        for e_item in reversed(record.evicted):
            self.active_deque.appendleft(e_item)
            self.active_count += 1
            self.active_sum += e_item[1]
            e_cp = e_item[2]
            cp_map[e_cp] = cp_map.get(e_cp, 0) + 1
            mheap.add(e_item[1])

        self.max_seen_ts = record.prev_max_ts
