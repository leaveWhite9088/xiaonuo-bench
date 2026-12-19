# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计、对顶双堆 O(log W) 动态中位数、乱序精确回退与可回滚账户状态机模块。"""
from __future__ import annotations

import bisect
from collections import OrderedDict, deque
import heapq
import pathlib
import threading

from .config import SLIDING_WINDOW_SECONDS
from .db import borrow_connection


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


class DualHeapSlidingMedian:
    """对顶双堆 + 延迟删除，以 O(log W) 摊还时间维护滑动窗口动态精确中位数。"""

    __slots__ = ("_lower", "_upper", "_delayed_lower", "_delayed_upper", "_lower_size", "_upper_size")

    def __init__(self) -> None:
        self._lower: list[int] = []  # 最大堆（存相反数 -val），有效规模 >= _upper_size
        self._upper: list[int] = []  # 最小堆（存 +val）
        self._delayed_lower: dict[int, int] = {}
        self._delayed_upper: dict[int, int] = {}
        self._lower_size = 0
        self._upper_size = 0

    def _prune_lower(self) -> None:
        while self._lower:
            val = -self._lower[0]
            cnt = self._delayed_lower.get(val, 0)
            if cnt > 0:
                heapq.heappop(self._lower)
                if cnt == 1:
                    del self._delayed_lower[val]
                else:
                    self._delayed_lower[val] = cnt - 1
            else:
                break

    def _prune_upper(self) -> None:
        while self._upper:
            val = self._upper[0]
            cnt = self._delayed_upper.get(val, 0)
            if cnt > 0:
                heapq.heappop(self._upper)
                if cnt == 1:
                    del self._delayed_upper[val]
                else:
                    self._delayed_upper[val] = cnt - 1
            else:
                break

    def _rebalance(self) -> None:
        if self._lower_size > self._upper_size + 1:
            self._prune_lower()
            val = -heapq.heappop(self._lower)
            heapq.heappush(self._upper, val)
            self._lower_size -= 1
            self._upper_size += 1
            self._prune_lower()
        elif self._lower_size < self._upper_size:
            self._prune_upper()
            val = heapq.heappop(self._upper)
            heapq.heappush(self._lower, -val)
            self._upper_size -= 1
            self._lower_size += 1
            self._prune_upper()

    def add(self, val: int) -> None:
        self._prune_lower()
        if not self._lower or val <= -self._lower[0]:
            heapq.heappush(self._lower, -val)
            self._lower_size += 1
        else:
            heapq.heappush(self._upper, val)
            self._upper_size += 1
        self._rebalance()

    def remove(self, val: int) -> None:
        self._prune_lower()
        if self._lower and val <= -self._lower[0]:
            self._lower_size -= 1
            if val == -self._lower[0]:
                heapq.heappop(self._lower)
                self._prune_lower()
            else:
                self._delayed_lower[val] = self._delayed_lower.get(val, 0) + 1
        else:
            self._prune_upper()
            self._upper_size -= 1
            if self._upper and val == self._upper[0]:
                heapq.heappop(self._upper)
                self._prune_upper()
            else:
                self._delayed_upper[val] = self._delayed_upper.get(val, 0) + 1
        self._rebalance()

    def median_with_extra(self, extra_val: int) -> int:
        """临时加入当前评估笔 extra_val 计算精确中位数后立即撤销，保持状态纯净。"""
        self.add(extra_val)
        self._prune_lower()
        self._prune_upper()
        total = self._lower_size + self._upper_size
        if total % 2 == 1:
            med = -self._lower[0]
        else:
            med = (-self._lower[0] + self._upper[0]) // 2
        self.remove(extra_val)
        return int(med)


class AccountWindowTracker:
    """单账户滑动时间窗状态机：单调序列走双端队列 + 对顶双堆 O(log W)；乱序时间戳自动走二分精确切片回退！"""

    __slots__ = (
        "account_id",
        "_all_sorted_ts",
        "_all_sorted_records",
        "_mono_q",
        "_mono_sum",
        "_mono_cp_counts",
        "_mono_median",
        "_last_eval_ts",
    )

    def __init__(self, account_id: str, init_rows: list[tuple[int, int, str]]) -> None:
        self.account_id = account_id
        # init_rows: list of (ts, amount_cents, counterparty_id)
        sorted_rows = sorted(init_rows, key=lambda x: x[0])
        self._all_sorted_ts: list[int] = [r[0] for r in sorted_rows]
        self._all_sorted_records: list[tuple[int, int, str]] = sorted_rows

        self._mono_q: deque[tuple[int, int, str]] = deque()
        self._mono_sum = 0
        self._mono_cp_counts: dict[str, int] = {}
        self._mono_median = DualHeapSlidingMedian()
        self._last_eval_ts: int | None = None

    def _reset_monotonic_to(self, target_ts: int) -> None:
        """将单调滑窗对齐到 [target_ts - 86400, target_ts] 的有序切片。"""
        win_start = target_ts - SLIDING_WINDOW_SECONDS
        lo = bisect.bisect_left(self._all_sorted_ts, win_start)
        hi = bisect.bisect_right(self._all_sorted_ts, target_ts)

        self._mono_q.clear()
        self._mono_sum = 0
        self._mono_cp_counts.clear()
        self._mono_median = DualHeapSlidingMedian()

        for idx in range(lo, hi):
            rec = self._all_sorted_records[idx]
            self._mono_q.append(rec)
            self._mono_sum += rec[1]
            cp = rec[2]
            self._mono_cp_counts[cp] = self._mono_cp_counts.get(cp, 0) + 1
            self._mono_median.add(rec[1])
        self._last_eval_ts = target_ts

    def query_with_candidate(self, ts: int, amount_cents: int, counterparty_id: str) -> tuple[int, int, int, int]:
        """计算包含当前候选交易 (ts, amount_cents, counterparty_id) 在内的 [ts - 86400, ts] 四维精确指标。

        返回 (win_tx_count, win_amount_cents, win_unique_cps, win_median_cents)。
        """
        win_start = ts - SLIDING_WINDOW_SECONDS
        max_existing_ts = self._all_sorted_ts[-1] if self._all_sorted_ts else None

        # 快速单调路径：当前查询 ts >= 已记录最大 ts 且 >= 上一次单调滑窗游标
        if (max_existing_ts is None or ts >= max_existing_ts) and (
            self._last_eval_ts is not None and ts >= self._last_eval_ts
        ):
            while self._mono_q and self._mono_q[0][0] < win_start:
                old_ts, old_amt, old_cp = self._mono_q.popleft()
                self._mono_sum -= old_amt
                c_cnt = self._mono_cp_counts.get(old_cp, 0)
                if c_cnt <= 1:
                    self._mono_cp_counts.pop(old_cp, None)
                else:
                    self._mono_cp_counts[old_cp] = c_cnt - 1
                self._mono_median.remove(old_amt)
            self._last_eval_ts = ts

            win_tx_count = len(self._mono_q) + 1
            win_amount = self._mono_sum + amount_cents
            win_unique_cps = len(self._mono_cp_counts) + (0 if counterparty_id in self._mono_cp_counts else 1)
            win_median = self._mono_median.median_with_extra(amount_cents)
            return win_tx_count, win_amount, win_unique_cps, win_median

        # 若首次查询且 ts >= max_existing_ts，初始化单调滑窗以服务后续同账户连续评估
        if self._last_eval_ts is None and (max_existing_ts is None or ts >= max_existing_ts):
            self._reset_monotonic_to(ts)
            win_tx_count = len(self._mono_q) + 1
            win_amount = self._mono_sum + amount_cents
            win_unique_cps = len(self._mono_cp_counts) + (0 if counterparty_id in self._mono_cp_counts else 1)
            win_median = self._mono_median.median_with_extra(amount_cents)
            return win_tx_count, win_amount, win_unique_cps, win_median

        # 乱序历史时间戳精确回退路径：用二分定位 [ts - 86400, ts] 切片，绝不漏算未来已入库点或误删未到期点！
        lo = bisect.bisect_left(self._all_sorted_ts, win_start)
        hi = bisect.bisect_right(self._all_sorted_ts, ts)
        amts = [amount_cents]
        cps = {counterparty_id}
        tot_amt = amount_cents
        for idx in range(lo, hi):
            _, r_amt, r_cp = self._all_sorted_records[idx]
            tot_amt += r_amt
            amts.append(r_amt)
            cps.add(r_cp)
        return len(amts), tot_amt, len(cps), compute_exact_median_cents(amts)

    def append_tx(self, ts: int, amount_cents: int, counterparty_id: str) -> tuple[int, bool]:
        """向账户窗口插入一笔交易，返回用于异常原子回滚的 undo_token = (insert_idx, appended_to_mono)。"""
        rec = (ts, amount_cents, counterparty_id)
        max_existing_ts = self._all_sorted_ts[-1] if self._all_sorted_ts else None
        if max_existing_ts is None or ts >= max_existing_ts:
            ins_idx = len(self._all_sorted_ts)
            self._all_sorted_ts.append(ts)
            self._all_sorted_records.append(rec)
            appended_mono = False
            if self._last_eval_ts is not None and ts >= self._last_eval_ts:
                win_start = ts - SLIDING_WINDOW_SECONDS
                while self._mono_q and self._mono_q[0][0] < win_start:
                    _, old_amt, old_cp = self._mono_q.popleft()
                    self._mono_sum -= old_amt
                    cc = self._mono_cp_counts.get(old_cp, 0)
                    if cc <= 1:
                        self._mono_cp_counts.pop(old_cp, None)
                    else:
                        self._mono_cp_counts[old_cp] = cc - 1
                    self._mono_median.remove(old_amt)
                self._mono_q.append(rec)
                self._mono_sum += amount_cents
                self._mono_cp_counts[counterparty_id] = self._mono_cp_counts.get(counterparty_id, 0) + 1
                self._mono_median.add(amount_cents)
                self._last_eval_ts = ts
                appended_mono = True
            return (ins_idx, appended_mono)
        else:
            ins_idx = bisect.bisect_right(self._all_sorted_ts, ts)
            self._all_sorted_ts.insert(ins_idx, ts)
            self._all_sorted_records.insert(ins_idx, rec)
            # 乱序插入使单调队列游标失效，下次单调请求时按需重建
            self._last_eval_ts = None
            return (ins_idx, False)

    def rollback_tx(self, undo_token: tuple[int, bool]) -> None:
        """精确撤销刚刚 append_tx 的记录，确保失败批次零内存污染。"""
        ins_idx, appended_mono = undo_token
        rec = self._all_sorted_records.pop(ins_idx)
        self._all_sorted_ts.pop(ins_idx)
        if appended_mono and self._mono_q:
            _, r_amt, r_cp = self._mono_q.pop()
            self._mono_sum -= r_amt
            cc = self._mono_cp_counts.get(r_cp, 0)
            if cc <= 1:
                self._mono_cp_counts.pop(r_cp, None)
            else:
                self._mono_cp_counts[r_cp] = cc - 1
            self._mono_median.remove(r_amt)
        else:
            self._last_eval_ts = None
        _ = rec


class TenantWindowRegistry:
    """有界 LRU 多租户账户滑窗管理器（按需从 idx_tx_tenant_acct_ts 索引加载单账户历史，严控常驻内存）。"""

    def __init__(self, max_accounts: int = 4096) -> None:
        self._max_accounts = max_accounts
        self._lock = threading.Lock()
        self._trackers: OrderedDict[tuple[str, str, str], AccountWindowTracker] = OrderedDict()

    def get_tracker(self, db_path: str, tenant_id: str, account_id: str) -> AccountWindowTracker:
        norm_db = str(pathlib.Path(db_path).resolve())
        key = (norm_db, tenant_id, account_id)
        with self._lock:
            tr = self._trackers.get(key)
            if tr is not None:
                self._trackers.move_to_end(key)
                return tr

        with borrow_connection(norm_db) as conn:
            rows = conn.execute(
                "SELECT ts, amount_cents, counterparty_id FROM transactions "
                "WHERE tenant_id = ? AND account_id = ? ORDER BY ts ASC",
                (tenant_id, account_id),
            ).fetchall()
        init_rows = [(int(r["ts"]), int(r["amount_cents"]), str(r["counterparty_id"])) for r in rows]
        built = AccountWindowTracker(account_id, init_rows)

        with self._lock:
            existing = self._trackers.get(key)
            if existing is not None:
                self._trackers.move_to_end(key)
                return existing
            self._trackers[key] = built
            while len(self._trackers) > self._max_accounts:
                self._trackers.popitem(last=False)
            return built


WINDOW_REGISTRY = TenantWindowRegistry(max_accounts=4096)
