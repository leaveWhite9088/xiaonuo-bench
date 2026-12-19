# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与动态金额中位数计算模块（支持单调增量与乱序精确回退）。"""
from __future__ import annotations

import bisect
from collections import deque
from typing import Any

from .config import SLIDING_WINDOW_SECONDS
from .db import get_db_connection
from .runtime import get_tenant_runtime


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


class AccountWindow:
    """单账户 24 小时滑动窗口状态（单调快路径 + 乱序时间戳精确回退）。"""

    __slots__ = ("history", "win_q", "sorted_amts", "cp_counts", "win_sum", "last_ts")

    def __init__(self) -> None:
        # 全量历史按 ts 升序保存 (ts, amount_cents, counterparty_id)，用于乱序时间戳精确回退
        self.history: list[tuple[int, int, str]] = []
        # 单调滑窗状态（针对 ts >= last_ts 的常见在线流）
        self.win_q: deque[tuple[int, int, str]] = deque()
        self.sorted_amts: list[int] = []
        self.cp_counts: dict[str, int] = {}
        self.win_sum: int = 0
        self.last_ts: int = -1

    def add_committed(self, ts: int, amount_cents: int, counterparty_id: str) -> None:
        rec = (ts, amount_cents, counterparty_id)
        if not self.history or ts >= self.history[-1][0]:
            self.history.append(rec)
        else:
            bisect.insort(self.history, rec)

        if ts >= self.last_ts:
            self.last_ts = ts
            self.win_q.append(rec)
            bisect.insort(self.sorted_amts, amount_cents)
            self.win_sum += amount_cents
            self.cp_counts[counterparty_id] = self.cp_counts.get(counterparty_id, 0) + 1
            cutoff = ts - SLIDING_WINDOW_SECONDS
            while self.win_q and self.win_q[0][0] < cutoff:
                _, old_amt, old_cp = self.win_q.popleft()
                self.win_sum -= old_amt
                idx = bisect.bisect_left(self.sorted_amts, old_amt)
                if idx < len(self.sorted_amts) and self.sorted_amts[idx] == old_amt:
                    self.sorted_amts.pop(idx)
                cnt = self.cp_counts.get(old_cp, 0)
                if cnt <= 1:
                    self.cp_counts.pop(old_cp, None)
                else:
                    self.cp_counts[old_cp] = cnt - 1
        elif ts >= self.last_ts - SLIDING_WINDOW_SECONDS:
            # 乱序但仍在当前活跃窗内：重建单调窗保持严格一致
            self._rebuild_monotonic_window(self.last_ts)

    def _rebuild_monotonic_window(self, anchor_ts: int) -> None:
        cutoff = anchor_ts - SLIDING_WINDOW_SECONDS
        self.win_q.clear()
        self.sorted_amts.clear()
        self.cp_counts.clear()
        self.win_sum = 0
        lo = bisect.bisect_left(self.history, (cutoff, -1, ""))
        for i in range(lo, len(self.history)):
            r_ts, r_amt, r_cp = self.history[i]
            if r_ts > anchor_ts:
                break
            self.win_q.append((r_ts, r_amt, r_cp))
            bisect.insort(self.sorted_amts, r_amt)
            self.win_sum += r_amt
            self.cp_counts[r_cp] = self.cp_counts.get(r_cp, 0) + 1

    def query_with_pending(
        self,
        ts: int,
        amount_cents: int,
        counterparty_id: str,
        pending: list[tuple[int, int, str]],
    ) -> tuple[int, int, int, int]:
        """无副作用计算包含当前交易与同批先序交易在内的精确四维滑窗统计。"""
        win_start = ts - SLIDING_WINDOW_SECONDS

        # 快路径：单调递增且无批内乱序
        if ts >= self.last_ts and not pending:
            # 仅统计 win_q 中 >= win_start 的部分
            if not self.win_q or self.win_q[0][0] >= win_start:
                cnt = len(self.sorted_amts) + 1
                total = self.win_sum + amount_cents
                unique_cps = len(self.cp_counts) + (0 if counterparty_id in self.cp_counts else 1)
                # O(log W) 计算插入 amount_cents 后的精确中位数
                median = _median_with_one_extra(self.sorted_amts, amount_cents)
                return cnt, total, unique_cps, median

        # 精确回退路径（含乱序时间戳或同批多笔叠加）
        amts: list[int] = [amount_cents]
        cps: set[str] = {counterparty_id}
        total = amount_cents

        lo = bisect.bisect_left(self.history, (win_start, -1, ""))
        hist = self.history
        n_hist = len(hist)
        for i in range(lo, n_hist):
            r_ts, r_amt, r_cp = hist[i]
            if r_ts > ts:
                break
            amts.append(r_amt)
            total += r_amt
            cps.add(r_cp)

        for p_ts, p_amt, p_cp in pending:
            if win_start <= p_ts <= ts:
                amts.append(p_amt)
                total += p_amt
                cps.add(p_cp)

        return len(amts), total, len(cps), compute_exact_median_cents(amts)


def _median_with_one_extra(sorted_amts: list[int], extra: int) -> int:
    """在有序列表逻辑插入单个元素后 O(log W) 获取精确中位数，不修改原列表。"""
    n_old = len(sorted_amts)
    if n_old == 0:
        return extra
    pos = bisect.bisect_left(sorted_amts, extra)
    n_new = n_old + 1

    def _at(k: int) -> int:
        if k < pos:
            return sorted_amts[k]
        if k == pos:
            return extra
        return sorted_amts[k - 1]

    mid = n_new // 2
    if n_new % 2 == 1:
        return int(_at(mid))
    return int((_at(mid - 1) + _at(mid)) // 2)


class TenantWindowState:
    """单租户全账户滑动窗口索引（随 SQLite 交易提交同步维护）。"""

    __slots__ = ("tenant_id", "accounts")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.accounts: dict[str, AccountWindow] = {}

    def get_account(self, account_id: str) -> AccountWindow:
        aw = self.accounts.get(account_id)
        if aw is None:
            aw = AccountWindow()
            self.accounts[account_id] = aw
        return aw

    def commit_batch(self, committed: list[tuple[str, int, int, str]]) -> None:
        for acct_id, ts, amt, cp_id in committed:
            self.get_account(acct_id).add_committed(ts, amt, cp_id)


def get_tenant_window_state(db_path: str, tenant_id: str) -> TenantWindowState:
    """获取或惰性初始化租户滑动窗口内存态（需在 rt.tx_lock 内调用）。"""
    rt = get_tenant_runtime(db_path, tenant_id)
    ws: TenantWindowState | None = rt.window_state
    if ws is not None:
        return ws

    ws = TenantWindowState(tenant_id)
    with get_db_connection(db_path) as conn:
        for r in conn.execute(
            "SELECT account_id, counterparty_id, amount_cents, ts "
            "FROM transactions WHERE tenant_id = ? ORDER BY ts ASC",
            (tenant_id,),
        ):
            ws.get_account(str(r["account_id"])).add_committed(
                int(r["ts"]),
                int(r["amount_cents"]),
                str(r["counterparty_id"]),
            )
    rt.window_state = ws
    return ws
