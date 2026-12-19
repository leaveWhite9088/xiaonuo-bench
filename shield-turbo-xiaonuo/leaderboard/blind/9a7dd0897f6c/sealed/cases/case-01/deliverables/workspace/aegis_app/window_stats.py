# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计、O(log W) 双堆动态中位数与乱序时间戳精确回退模块。"""
from __future__ import annotations

from collections import OrderedDict, deque
import heapq
import sqlite3

from .config import SLIDING_WINDOW_SECONDS

MAX_CACHED_ACCOUNTS = 512


def compute_exact_median_cents(amounts: list[int]) -> int:
    """计算非空整数金额列表的精确中位数（O(N log N) Timsort，偶数取中间两数整除均值）。"""
    if not amounts:
        return 0
    ordered = sorted(amounts)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)


class _DualHeapMedian:
    """支持惰性删除与自动压缩的 O(log W) 精确动态中位数双堆结构。"""

    __slots__ = ("_lo", "_hi", "_del_lo", "_del_hi", "_lo_sz", "_hi_sz")

    def __init__(self, initial_values: list[int] | None = None) -> None:
        self._lo: list[int] = []  # 最大堆（存负值）
        self._hi: list[int] = []  # 最小堆（存正值）
        self._del_lo: dict[int, int] = {}
        self._del_hi: dict[int, int] = {}
        self._lo_sz = 0
        self._hi_sz = 0
        if initial_values:
            ordered = sorted(initial_values)
            mid = (len(ordered) + 1) // 2
            self._lo = [-v for v in ordered[:mid]]
            heapq.heapify(self._lo)
            self._hi = list(ordered[mid:])
            heapq.heapify(self._hi)
            self._lo_sz = mid
            self._hi_sz = len(ordered) - mid

    def _prune_lo(self) -> None:
        lo = self._lo
        del_lo = self._del_lo
        while lo:
            val = -lo[0]
            cnt = del_lo.get(val)
            if cnt:
                heapq.heappop(lo)
                if cnt == 1:
                    del del_lo[val]
                else:
                    del_lo[val] = cnt - 1
            else:
                break

    def _prune_hi(self) -> None:
        hi = self._hi
        del_hi = self._del_hi
        while hi:
            val = hi[0]
            cnt = del_hi.get(val)
            if cnt:
                heapq.heappop(hi)
                if cnt == 1:
                    del del_hi[val]
                else:
                    del_hi[val] = cnt - 1
            else:
                break

    def _compact(self) -> None:
        live: list[int] = []
        rem_lo = dict(self._del_lo)
        for neg_v in self._lo:
            v = -neg_v
            c = rem_lo.get(v)
            if c:
                if c == 1:
                    del rem_lo[v]
                else:
                    rem_lo[v] = c - 1
            else:
                live.append(v)
        rem_hi = dict(self._del_hi)
        for v in self._hi:
            c = rem_hi.get(v)
            if c:
                if c == 1:
                    del rem_hi[v]
                else:
                    rem_hi[v] = c - 1
            else:
                live.append(v)
        live.sort()
        mid = (len(live) + 1) // 2
        self._lo = [-v for v in live[:mid]]
        heapq.heapify(self._lo)
        self._hi = live[mid:]
        heapq.heapify(self._hi)
        self._del_lo.clear()
        self._del_hi.clear()
        self._lo_sz = mid
        self._hi_sz = len(live) - mid

    def _rebalance(self) -> None:
        while self._lo_sz > self._hi_sz + 1:
            self._prune_lo()
            val = -heapq.heappop(self._lo)
            heapq.heappush(self._hi, val)
            self._lo_sz -= 1
            self._hi_sz += 1
        while self._lo_sz < self._hi_sz:
            self._prune_hi()
            val = heapq.heappop(self._hi)
            heapq.heappush(self._lo, -val)
            self._hi_sz -= 1
            self._lo_sz += 1
        self._prune_lo()
        self._prune_hi()
        total_live = self._lo_sz + self._hi_sz
        if len(self._lo) + len(self._hi) > 2 * total_live + 64:
            self._compact()

    def add(self, value: int) -> None:
        self._prune_lo()
        if self._lo_sz == 0 or value <= -self._lo[0]:
            heapq.heappush(self._lo, -value)
            self._lo_sz += 1
        else:
            heapq.heappush(self._hi, value)
            self._hi_sz += 1
        self._rebalance()

    def remove(self, value: int) -> None:
        self._prune_lo()
        if self._lo_sz > 0 and value <= -self._lo[0]:
            self._del_lo[value] = self._del_lo.get(value, 0) + 1
            self._lo_sz -= 1
        else:
            self._del_hi[value] = self._del_hi.get(value, 0) + 1
            self._hi_sz -= 1
        self._rebalance()

    def median(self) -> int:
        self._prune_lo()
        self._prune_hi()
        total = self._lo_sz + self._hi_sz
        if total == 0:
            return 0
        if self._lo_sz > self._hi_sz:
            return -self._lo[0]
        return (-self._lo[0] + self._hi[0]) // 2


class AccountWindowState:
    """单账户 24 小时单调滑动窗口状态（内置 next_db_ts 哨兵保证预置未来行不漏算）。"""

    __slots__ = ("dq", "amount_sum", "cp_counts", "median_tracker", "max_ts", "next_db_ts")

    def __init__(
        self,
        initial_rows: list[tuple[int, int, str]],
        max_ts: int,
        next_db_ts: int | None,
    ) -> None:
        self.dq: deque[tuple[int, int, str]] = deque(initial_rows)
        total = 0
        cps: dict[str, int] = {}
        amts: list[int] = []
        for _, amt, cp in initial_rows:
            total += amt
            cps[cp] = cps.get(cp, 0) + 1
            amts.append(amt)
        self.amount_sum = total
        self.cp_counts = cps
        self.median_tracker = _DualHeapMedian(amts)
        self.max_ts = max_ts
        self.next_db_ts = next_db_ts

    def can_serve_monotonic(self, ts: int) -> bool:
        if ts < self.max_ts:
            return False
        if self.next_db_ts is not None and ts >= self.next_db_ts:
            return False
        return True

    def advance_and_insert(self, ts: int, amount_cents: int, counterparty_id: str) -> tuple[int, int, int, int]:
        win_start = ts - SLIDING_WINDOW_SECONDS
        dq = self.dq
        cps = self.cp_counts
        mt = self.median_tracker
        while dq and dq[0][0] < win_start:
            _, old_amt, old_cp = dq.popleft()
            self.amount_sum -= old_amt
            prev_c = cps[old_cp]
            if prev_c == 1:
                del cps[old_cp]
            else:
                cps[old_cp] = prev_c - 1
            mt.remove(old_amt)

        dq.append((ts, amount_cents, counterparty_id))
        self.amount_sum += amount_cents
        cps[counterparty_id] = cps.get(counterparty_id, 0) + 1
        mt.add(amount_cents)
        self.max_ts = ts
        return len(dq), self.amount_sum, len(cps), mt.median()


def _load_account_window_from_db(
    conn: sqlite3.Connection,
    tenant_id: str,
    account_id: str,
    eval_ts: int,
) -> AccountWindowState:
    win_start = eval_ts - SLIDING_WINDOW_SECONDS
    rows = conn.execute(
        "SELECT ts, amount_cents, counterparty_id FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ? "
        "ORDER BY ts ASC",
        (tenant_id, account_id, win_start, eval_ts),
    ).fetchall()
    init_rows = [(int(r["ts"]), int(r["amount_cents"]), str(r["counterparty_id"])) for r in rows]
    nxt_row = conn.execute(
        "SELECT ts FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts > ? "
        "ORDER BY ts ASC LIMIT 1",
        (tenant_id, account_id, eval_ts),
    ).fetchone()
    next_db_ts = int(nxt_row["ts"]) if nxt_row is not None else None
    return AccountWindowState(init_rows, eval_ts, next_db_ts)


def compute_window_stats_exact_fallback(
    conn: sqlite3.Connection,
    tenant_id: str,
    account_id: str,
    ts: int,
    amount_cents: int,
    counterparty_id: str,
    batch_acct_prior: list[tuple[int, int, str]],
) -> tuple[int, int, int, int]:
    """针对乱序时间戳的精确回退统计：使用复合索引查询历史窗口并合并本批先序交易。"""
    win_start = ts - SLIDING_WINDOW_SECONDS
    rows = conn.execute(
        "SELECT amount_cents, counterparty_id FROM transactions "
        "WHERE tenant_id = ? AND account_id = ? AND ts >= ? AND ts <= ?",
        (tenant_id, account_id, win_start, ts),
    ).fetchall()

    amounts: list[int] = [amount_cents]
    cps: set[str] = {counterparty_id}
    total_amt = amount_cents

    for r in rows:
        h_amt = int(r["amount_cents"])
        amounts.append(h_amt)
        total_amt += h_amt
        cps.add(str(r["counterparty_id"]))

    for p_ts, p_amt, p_cp in batch_acct_prior:
        if win_start <= p_ts <= ts:
            amounts.append(p_amt)
            total_amt += p_amt
            cps.add(p_cp)

    return len(amounts), total_amt, len(cps), compute_exact_median_cents(amounts)


class TenantWindowCache:
    """租户有界 LRU 账户滑窗缓存（支持批次失败 O(|touched|) 零污染回滚）。"""

    def __init__(self, max_accounts: int = MAX_CACHED_ACCOUNTS) -> None:
        self._max_accounts = max_accounts
        self._accounts: OrderedDict[str, AccountWindowState] = OrderedDict()

    def get_or_load_monotonic(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        account_id: str,
        ts: int,
        amount_cents: int,
        counterparty_id: str,
        *,
        has_prior_batch_oos: bool,
        batch_acct_prior: list[tuple[int, int, str]],
    ) -> tuple[tuple[int, int, int, int], bool]:
        """返回 ((count, sum, unique_cps, median), used_oos_fallback)。"""
        if has_prior_batch_oos:
            stats = compute_window_stats_exact_fallback(
                conn, tenant_id, account_id, ts, amount_cents, counterparty_id, batch_acct_prior
            )
            return stats, True

        state = self._accounts.get(account_id)
        if state is not None:
            if state.can_serve_monotonic(ts):
                self._accounts.move_to_end(account_id)
                return state.advance_and_insert(ts, amount_cents, counterparty_id), False
            if ts < state.max_ts:
                # 乱序到达：不破坏单调窗口，精确走索引回退并由调用方在提交后失效该账户
                stats = compute_window_stats_exact_fallback(
                    conn, tenant_id, account_id, ts, amount_cents, counterparty_id, batch_acct_prior
                )
                return stats, True
            # ts >= next_db_ts：存在先前未加载的数据库历史行，按新 ts 重载
            del self._accounts[account_id]

        loaded = _load_account_window_from_db(conn, tenant_id, account_id, ts)
        self._accounts[account_id] = loaded
        self._accounts.move_to_end(account_id)
        while len(self._accounts) > self._max_accounts:
            self._accounts.popitem(last=False)
        return loaded.advance_and_insert(ts, amount_cents, counterparty_id), False

    def drop_accounts(self, account_ids: set[str]) -> None:
        for aid in account_ids:
            self._accounts.pop(aid, None)
