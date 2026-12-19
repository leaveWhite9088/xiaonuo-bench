# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与动态金额中位数计算模块。

性能改造要点：
- 原实现使用**交换排序 O(n^2)** 求中位数，窗口内笔数增长时呈二次劣化；
- 现改为「有序金额序列（`bisect.insort` 维护）+ 双指针窗口滑动」：
  中位数读取恒为 O(1)，单笔入窗/出窗 O(log W)；
- 窗口由两部分构成且**逐位对齐原版逐笔提交语义**：
  ① 批前数据库快照行（ts 升序，双指针按 [ts-86400, ts] 精确进出窗口）；
  ② 同批已落库的先行交易（按 ts 精确判定是否落在当前窗口内）。
  因此即使批内时间戳乱序，统计结果也与「逐笔单独提交」完全一致。
"""
from __future__ import annotations

import bisect

from .config import SLIDING_WINDOW_SECONDS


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


class SlidingAccountWindow:
    """单个账户在 [ts - 86400, ts] 窗口内的四维增量统计（笔数/总额/唯一对手方/精确中位数）。

    `snap_rows` 必须是**批前快照**（本批插入前从数据库读出）且按 ts 升序；
    `add_live` 用于并入同批先行交易。
    """

    __slots__ = (
        "_snap_ts",
        "_snap_rows",
        "_lo",
        "_hi",
        "_live",
        "_amounts",
        "_cps",
        "_count",
        "_total",
        "_ts",
    )

    def __init__(self, snap_rows: list[tuple[int, int, str]] | None = None) -> None:
        rows = list(snap_rows or ())
        rows.sort(key=lambda r: r[0])
        self._snap_ts = [r[0] for r in rows]
        self._snap_rows = rows
        self._lo = 0
        self._hi = 0
        self._live: list[list] = []  # [ts, amount_cents, counterparty_id, linked]
        self._amounts: list[int] = []
        self._cps: dict[str, int] = {}
        self._count = 0
        self._total = 0
        self._ts = -1

    # ---- 内部多集合维护 ------------------------------------------------
    def _link(self, amount_cents: int, counterparty_id: str) -> None:
        bisect.insort(self._amounts, amount_cents)
        self._cps[counterparty_id] = self._cps.get(counterparty_id, 0) + 1
        self._count += 1
        self._total += amount_cents

    def _unlink(self, amount_cents: int, counterparty_id: str) -> None:
        amounts = self._amounts
        idx = bisect.bisect_left(amounts, amount_cents)
        if idx < len(amounts) and amounts[idx] == amount_cents:
            del amounts[idx]
        left = self._cps.get(counterparty_id, 0) - 1
        if left <= 0:
            self._cps.pop(counterparty_id, None)
        else:
            self._cps[counterparty_id] = left
        self._count -= 1
        self._total -= amount_cents

    # ---- 窗口推进 -------------------------------------------------------
    def advance_to(self, ts: int) -> None:
        """把窗口推进到 [ts - 86400, ts]（时间单调不减时增量推进）。"""
        if self._ts >= 0 and ts < self._ts:
            self.rebuild(ts)
            return
        win_start = ts - SLIDING_WINDOW_SECONDS
        snap_ts = self._snap_ts
        snap_rows = self._snap_rows
        while self._hi < len(snap_ts) and snap_ts[self._hi] <= ts:
            _t, amount, cp = snap_rows[self._hi]
            self._link(amount, cp)
            self._hi += 1
        while self._lo < self._hi and snap_ts[self._lo] < win_start:
            _t, amount, cp = snap_rows[self._lo]
            self._unlink(amount, cp)
            self._lo += 1
        for entry in self._live:
            inside = win_start <= entry[0] <= ts
            if inside and not entry[3]:
                self._link(entry[1], entry[2])
                entry[3] = True
            elif not inside and entry[3]:
                self._unlink(entry[1], entry[2])
                entry[3] = False
        self._ts = ts

    def rebuild(self, ts: int) -> None:
        """乱序时间戳回退路径：从快照与同批记录重新精确重建窗口。"""
        self._lo = 0
        self._hi = 0
        self._amounts = []
        self._cps = {}
        self._count = 0
        self._total = 0
        for entry in self._live:
            entry[3] = False
        self._ts = -1
        self.advance_to(ts)

    def add_live(self, ts: int, amount_cents: int, counterparty_id: str) -> None:
        """并入同批先行交易（其是否在窗口内由 advance_to 按 ts 精确判定）。"""
        entry = [ts, amount_cents, counterparty_id, False]
        if self._ts >= 0 and (self._ts - SLIDING_WINDOW_SECONDS) <= ts <= self._ts:
            self._link(amount_cents, counterparty_id)
            entry[3] = True
        self._live.append(entry)

    # ---- 读取 -----------------------------------------------------------
    @property
    def tx_count(self) -> int:
        return self._count

    @property
    def amount_cents(self) -> int:
        return self._total

    @property
    def unique_counterparties(self) -> int:
        return len(self._cps)

    def median_cents(self) -> int:
        vals = self._amounts
        n = len(vals)
        if n == 0:
            return 0
        mid = n // 2
        if n % 2 == 1:
            return int(vals[mid])
        return int((vals[mid - 1] + vals[mid]) // 2)
