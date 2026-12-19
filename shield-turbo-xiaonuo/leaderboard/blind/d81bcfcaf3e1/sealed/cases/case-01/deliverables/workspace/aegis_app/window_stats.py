# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与动态金额中位数计算模块（对顶双堆 + 乱序精确回退）。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import heapq

from .config import SLIDING_WINDOW_SECONDS
from .db import TenantRuntime, pooled_connection


class DualHeapMedian:
    """支持 O(log W) 插入、O(log W) 懒删除、O(1) 精确整数中位数查询的对顶双堆（双 delayed 表防跨堆误删）。"""

    __slots__ = ("_lo", "_hi", "_lo_size", "_hi_size", "_delayed_lo", "_delayed_hi")

    def __init__(self) -> None:
        self._lo: list[int] = []  # max-heap via negation
        self._hi: list[int] = []  # min-heap
        self._lo_size = 0
        self._hi_size = 0
        self._delayed_lo: dict[int, int] = defaultdict(int)
        self._delayed_hi: dict[int, int] = defaultdict(int)

    def __len__(self) -> int:
        return self._lo_size + self._hi_size

    def _prune_lo(self) -> None:
        delayed = self._delayed_lo
        lo = self._lo
        while lo:
            val = -lo[0]
            cnt = delayed.get(val, 0)
            if cnt > 0:
                if cnt == 1:
                    del delayed[val]
                else:
                    delayed[val] = cnt - 1
                heapq.heappop(lo)
            else:
                break

    def _prune_hi(self) -> None:
        delayed = self._delayed_hi
        hi = self._hi
        while hi:
            val = hi[0]
            cnt = delayed.get(val, 0)
            if cnt > 0:
                if cnt == 1:
                    del delayed[val]
                else:
                    delayed[val] = cnt - 1
                heapq.heappop(hi)
            else:
                break

    def _rebalance(self) -> None:
        if self._lo_size == 0 and self._hi_size == 0:
            self.clear()
            return
        while self._lo_size > self._hi_size + 1:
            self._prune_lo()
            val = -heapq.heappop(self._lo)
            self._lo_size -= 1
            heapq.heappush(self._hi, val)
            self._hi_size += 1
        while self._hi_size > self._lo_size:
            self._prune_hi()
            val = heapq.heappop(self._hi)
            self._hi_size -= 1
            heapq.heappush(self._lo, -val)
            self._lo_size += 1
        self._prune_lo()
        self._prune_hi()

    def push(self, value: int) -> None:
        if self._lo_size > 0:
            self._prune_lo()
        if self._lo_size == 0 or value <= -self._lo[0]:
            heapq.heappush(self._lo, -value)
            self._lo_size += 1
        else:
            heapq.heappush(self._hi, value)
            self._hi_size += 1
        self._rebalance()

    def remove(self, value: int) -> None:
        if self._lo_size == 0 and self._hi_size == 0:
            return
        self._prune_lo()
        if self._lo_size > 0 and value <= -self._lo[0]:
            self._lo_size -= 1
            self._delayed_lo[value] += 1
        else:
            self._hi_size -= 1
            self._delayed_hi[value] += 1
        self._rebalance()

    def median(self) -> int:
        total = self._lo_size + self._hi_size
        if total == 0:
            return 0
        self._prune_lo()
        if total & 1:
            return int(-self._lo[0])
        self._prune_hi()
        return int((-self._lo[0] + self._hi[0]) // 2)

    def clear(self) -> None:
        self._lo.clear()
        self._hi.clear()
        self._lo_size = 0
        self._hi_size = 0
        self._delayed_lo.clear()
        self._delayed_hi.clear()


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算非空整数金额列表的精确中位数（O(N log N)，偶数个取中间两数整除均值）。"""
    n = len(amounts)
    if n == 0:
        return 0
    ordered = sorted(amounts)
    mid = n // 2
    if n & 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)


class _AccountWindow:
    """单账户 24h 滑动窗口：单调时间戳均摊 O(log W)，乱序时间戳精确 bisect 回退。"""

    __slots__ = (
        "ts_list",
        "amt_list",
        "cp_list",
        "max_ts",
        "mono_valid",
        "active_lo",
        "active_hi",
        "sum_amount",
        "cp_counts",
        "heap",
    )

    def __init__(self) -> None:
        self.ts_list: list[int] = []
        self.amt_list: list[int] = []
        self.cp_list: list[str] = []
        self.max_ts = -1
        self.mono_valid = True
        self.active_lo = 0
        self.active_hi = 0
        self.sum_amount = 0
        self.cp_counts: dict[str, int] = {}
        self.heap = DualHeapMedian()

    def _add_to_mono(self, amt: int, cp: str) -> None:
        self.sum_amount += amt
        self.cp_counts[cp] = self.cp_counts.get(cp, 0) + 1
        self.heap.push(amt)

    def _remove_from_mono(self, amt: int, cp: str) -> None:
        self.sum_amount -= amt
        cnt = self.cp_counts[cp]
        if cnt <= 1:
            del self.cp_counts[cp]
        else:
            self.cp_counts[cp] = cnt - 1
        self.heap.remove(amt)

    def _rebuild_mono(self, win_start: int, win_end: int) -> None:
        lo = bisect_left(self.ts_list, win_start)
        hi = bisect_right(self.ts_list, win_end)
        self.heap.clear()
        self.cp_counts.clear()
        self.sum_amount = 0
        self.active_lo = lo
        self.active_hi = hi
        for i in range(lo, hi):
            self._add_to_mono(self.amt_list[i], self.cp_list[i])
        self.mono_valid = True

    def _advance_mono_to(self, win_start: int, win_end: int) -> None:
        if not self.mono_valid:
            self._rebuild_mono(win_start, win_end)
            return
        n = len(self.ts_list)
        if self.active_lo > n or self.active_hi > n:
            self._rebuild_mono(win_start, win_end)
            return
        if self.active_lo < self.active_hi and self.ts_list[self.active_lo] > win_end:
            self._rebuild_mono(win_start, win_end)
            return
        if self.active_lo > 0 and self.ts_list[self.active_lo - 1] >= win_start:
            self._rebuild_mono(win_start, win_end)
            return

        while self.active_lo < self.active_hi and self.ts_list[self.active_lo] < win_start:
            self._remove_from_mono(self.amt_list[self.active_lo], self.cp_list[self.active_lo])
            self.active_lo += 1
        while self.active_hi < n and self.ts_list[self.active_hi] <= win_end:
            t = self.ts_list[self.active_hi]
            if t >= win_start:
                self._add_to_mono(self.amt_list[self.active_hi], self.cp_list[self.active_hi])
            self.active_hi += 1

    def preview(
        self,
        ts: int,
        amount_cents: int,
        counterparty_id: str,
        overlay: list[tuple[int, int, str]] | None,
    ) -> tuple[int, int, int, int]:
        """计算加入当前交易（及批内未提交 overlay）后的四维窗口指标，不污染已提交历史。"""
        win_start = ts - SLIDING_WINDOW_SECONDS

        if ts >= self.max_ts:
            self._advance_mono_to(win_start, ts)
            pushed: list[tuple[int, str]] = []
            try:
                if overlay:
                    for o_ts, o_amt, o_cp in overlay:
                        if win_start <= o_ts <= ts:
                            self._add_to_mono(o_amt, o_cp)
                            pushed.append((o_amt, o_cp))
                self._add_to_mono(amount_cents, counterparty_id)
                pushed.append((amount_cents, counterparty_id))
                return (
                    len(self.heap),
                    self.sum_amount,
                    len(self.cp_counts),
                    self.heap.median(),
                )
            finally:
                for p_amt, p_cp in reversed(pushed):
                    self._remove_from_mono(p_amt, p_cp)

        # 乱序时间戳精确回退（绝不混入 r_ts > ts 的未来交易）
        lo = bisect_left(self.ts_list, win_start)
        hi = bisect_right(self.ts_list, ts)
        amounts: list[int] = [amount_cents]
        total_amt = amount_cents
        cps: set[str] = {counterparty_id}
        for i in range(lo, hi):
            a = self.amt_list[i]
            amounts.append(a)
            total_amt += a
            cps.add(self.cp_list[i])
        if overlay:
            for o_ts, o_amt, o_cp in overlay:
                if win_start <= o_ts <= ts:
                    amounts.append(o_amt)
                    total_amt += o_amt
                    cps.add(o_cp)
        return len(amounts), total_amt, len(cps), compute_exact_median_cents(amounts)

    def commit(self, ts: int, amount_cents: int, counterparty_id: str) -> None:
        """在 SQLite 事务 COMMIT 成功后正式将交易并入已提交历史索引。"""
        if ts >= self.max_ts:
            self.ts_list.append(ts)
            self.amt_list.append(amount_cents)
            self.cp_list.append(counterparty_id)
            self.max_ts = ts
            if self.mono_valid and self.active_hi == len(self.ts_list) - 1:
                self._add_to_mono(amount_cents, counterparty_id)
                self.active_hi = len(self.ts_list)
            else:
                self.mono_valid = False
        else:
            pos = bisect_right(self.ts_list, ts)
            self.ts_list.insert(pos, ts)
            self.amt_list.insert(pos, amount_cents)
            self.cp_list.insert(pos, counterparty_id)
            self.mono_valid = False


class TenantWindowState:
    """单租户全账户滑动窗口索引（仅在 SQLite COMMIT 后接收批提交）。"""

    __slots__ = ("tenant_id", "accounts")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.accounts: dict[str, _AccountWindow] = {}

    def _get_or_create(self, account_id: str) -> _AccountWindow:
        acct = self.accounts.get(account_id)
        if acct is None:
            acct = _AccountWindow()
            self.accounts[account_id] = acct
        return acct

    def preview_tx(
        self,
        account_id: str,
        counterparty_id: str,
        amount_cents: int,
        ts: int,
        overlay: list[tuple[int, int, str]] | None,
    ) -> tuple[int, int, int, int]:
        acct = self.accounts.get(account_id)
        if acct is None:
            win_start = ts - SLIDING_WINDOW_SECONDS
            amounts = [amount_cents]
            total_amt = amount_cents
            cps = {counterparty_id}
            if overlay:
                for o_ts, o_amt, o_cp in overlay:
                    if win_start <= o_ts <= ts:
                        amounts.append(o_amt)
                        total_amt += o_amt
                        cps.add(o_cp)
            return len(amounts), total_amt, len(cps), compute_exact_median_cents(amounts)
        return acct.preview(ts, amount_cents, counterparty_id, overlay)

    def commit_batch(self, committed_items: list[tuple[str, str, int, int]]) -> None:
        """committed_items 元素为 (account_id, counterparty_id, amount_cents, ts)。"""
        for account_id, counterparty_id, amount_cents, ts in committed_items:
            self._get_or_create(account_id).commit(ts, amount_cents, counterparty_id)


def ensure_window_state(db_path: str, tenant_rt: TenantRuntime) -> TenantWindowState:
    state: TenantWindowState | None = tenant_rt.window_state
    if state is not None:
        return state
    state = TenantWindowState(tenant_rt.tenant_id)
    with pooled_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT account_id, counterparty_id, amount_cents, ts "
            "FROM transactions WHERE tenant_id = ? ORDER BY account_id ASC, ts ASC",
            (tenant_rt.tenant_id,),
        ).fetchall()
    for r in rows:
        acct = state._get_or_create(str(r["account_id"]))
        ts_val = int(r["ts"])
        acct.ts_list.append(ts_val)
        acct.amt_list.append(int(r["amount_cents"]))
        acct.cp_list.append(str(r["counterparty_id"]))
        if ts_val > acct.max_ts:
            acct.max_ts = ts_val
    for acct in state.accounts.values():
        acct.mono_valid = False
    tenant_rt.window_state = state
    return state
