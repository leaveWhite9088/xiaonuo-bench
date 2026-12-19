# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（内存邻接表 + 查询端出发双跳早停 BFS）。"""
from __future__ import annotations

from bisect import bisect_right, insort
from collections import deque
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import TenantRuntime, get_runtime, pooled_connection, write_transaction
from .middleware import parse_strict_bool, validate_safe_id


def _edge_active_in_window(ts_list: list[int], win_start: int, win_end: int) -> bool:
    """判断节点对的有序时间戳列表中是否存在落入 [win_start, win_end] 的活跃边。"""
    if not ts_list:
        return False
    last = ts_list[-1]
    if last < win_start:
        return False
    if last <= win_end:
        return True
    idx = bisect_right(ts_list, win_end) - 1
    return idx >= 0 and ts_list[idx] >= win_start


class TenantContagionState:
    """单租户活跃交易无向图与受制裁实体集合（支持批内 overlay 隔离与事务后提交）。"""

    __slots__ = ("tenant_id", "sanctioned", "adj")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.sanctioned: set[str] = set()
        # node -> {neighbor -> sorted list of tx timestamps}
        self.adj: dict[str, dict[str, list[int]]] = {}

    def _add_edge(self, u: str, v: str, ts: int) -> None:
        nu = self.adj.get(u)
        if nu is None:
            nu = {}
            self.adj[u] = nu
        lst = nu.get(v)
        if lst is None:
            nu[v] = [ts]
        elif ts >= lst[-1]:
            lst.append(ts)
        else:
            insort(lst, ts)

    def add_undirected_edge(self, account_id: str, counterparty_id: str, ts: int) -> None:
        self._add_edge(account_id, counterparty_id, ts)
        if counterparty_id != account_id:
            self._add_edge(counterparty_id, account_id, ts)

    def commit_batch_edges(self, committed_items: list[tuple[str, str, int, int]]) -> None:
        """committed_items 元素为 (account_id, counterparty_id, amount_cents, ts)。"""
        for account_id, counterparty_id, _, ts in committed_items:
            self.add_undirected_edge(account_id, counterparty_id, ts)

    def compute_hop(
        self,
        account_id: str,
        counterparty_id: str,
        ts: int,
        overlay_adj: dict[str, dict[str, list[int]]] | None = None,
    ) -> int:
        """从查询端点 {account_id, counterparty_id} 出发做最多 2 步 BFS，命中黑名单立即早停。"""
        sanctioned = self.sanctioned
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1

        win_start = ts - SLIDING_WINDOW_SECONDS
        visited: set[str] = {account_id, counterparty_id}
        queue: deque[tuple[str, int]] = deque((n, 0) for n in visited)
        global_adj = self.adj

        while queue:
            curr, dist = queue.popleft()
            next_dist = dist + 1
            # 1) 扫描全局已提交邻接表
            g_nbrs = global_adj.get(curr)
            if g_nbrs:
                for nxt, ts_list in g_nbrs.items():
                    if nxt in visited:
                        continue
                    if not _edge_active_in_window(ts_list, win_start, ts):
                        continue
                    if nxt in sanctioned:
                        return next_dist + 1
                    visited.add(nxt)
                    if next_dist < 2:
                        queue.append((nxt, next_dist))
            # 2) 扫描批内未提交 overlay 邻接表
            if overlay_adj:
                o_nbrs = overlay_adj.get(curr)
                if o_nbrs:
                    for nxt, ts_list in o_nbrs.items():
                        if nxt in visited:
                            continue
                        if not _edge_active_in_window(ts_list, win_start, ts):
                            continue
                        if nxt in sanctioned:
                            return next_dist + 1
                        visited.add(nxt)
                        if next_dist < 2:
                            queue.append((nxt, next_dist))
        return 0


def ensure_contagion_state(db_path: str, tenant_rt: TenantRuntime) -> TenantContagionState:
    state: TenantContagionState | None = tenant_rt.contagion_state
    if state is not None:
        return state
    with tenant_rt.sanction_lock:
        state = tenant_rt.contagion_state
        if state is not None:
            return state
        state = TenantContagionState(tenant_rt.tenant_id)
        with pooled_connection(db_path) as conn:
            s_rows = conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (tenant_rt.tenant_id,),
            ).fetchall()
            tx_rows = conn.execute(
                "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ? ORDER BY ts ASC",
                (tenant_rt.tenant_id,),
            ).fetchall()
        state.sanctioned = {str(r["entity_id"]) for r in s_rows}
        for r in tx_rows:
            state.add_undirected_edge(str(r["account_id"]), str(r["counterparty_id"]), int(r["ts"]))
        tenant_rt.contagion_state = state
        return state


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示跳数）。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = ensure_contagion_state(db_path, tenant_rt)
    with tenant_rt.sanction_lock:
        return state.compute_hop(account_id, counterparty_id, int(ts))


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单，并同步递增 sanction_epoch。"""
    require_admin(caller)
    ent = validate_safe_id(entity_id, field="entity_id")
    src = str(list_source or "CUSTOM").strip()
    if len(src) > 64 or "\x00" in src:
        raise ValueError("Invalid list_source")
    act_bool = parse_strict_bool(active, field="active", default=True)
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if act_bool else 0

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
            conn.execute(
                "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
                "active = excluded.active, updated_at = excluded.updated_at",
                (caller.tenant_id, ent, src, act_val, now_ts),
            )
        with tenant_rt.sanction_lock:
            state: TenantContagionState | None = tenant_rt.contagion_state
            if state is not None:
                if act_bool:
                    state.sanctioned.add(ent)
                else:
                    state.sanctioned.discard(ent)
            tenant_rt.sanction_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": src,
        "active": act_bool,
        "updated_at": now_ts,
    }
