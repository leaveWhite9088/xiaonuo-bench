# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（增量邻接图 + 双向 2 跳 BFS）与名单管理模块。"""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import borrow_connection
from .state import get_tenant_state


class TenantContagionGraph:
    """按租户维护的增量交易关联无向图（节点 -> 邻居 -> 时间戳列表）与活跃制裁名单。"""

    __slots__ = ("loaded", "adj", "sanction_epoch", "sanctioned")

    def __init__(self) -> None:
        self.loaded: bool = False
        # u -> {v: list[int ts]}
        self.adj: dict[str, dict[str, list[int]]] = {}
        self.sanction_epoch: int = -1
        self.sanctioned: frozenset[str] = frozenset()

    def add_edge(self, u: str, v: str, ts: int) -> None:
        if u == v:
            self.adj.setdefault(u, {}).setdefault(v, []).append(ts)
            return
        self.adj.setdefault(u, {}).setdefault(v, []).append(ts)
        self.adj.setdefault(v, {}).setdefault(u, []).append(ts)

    def has_active_edge(self, ts_list: list[int], win_start: int, ts_end: int) -> bool:
        # 逆序扫描（新边通常在末尾，命中极快）
        for e_ts in reversed(ts_list):
            if win_start <= e_ts <= ts_end:
                return True
        return False


def _ensure_graph_loaded(db_path: str, tenant_id: str, conn: Any | None = None) -> TenantContagionGraph:
    ts = get_tenant_state(db_path, tenant_id)
    with ts.sanction_lock:
        graph: TenantContagionGraph | None = ts.sanction_cache
        if graph is None:
            graph = TenantContagionGraph()
            ts.sanction_cache = graph

        if not graph.loaded:
            if conn is not None:
                tx_rows = conn.execute(
                    "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ?",
                    (tenant_id,),
                ).fetchall()
                s_rows = conn.execute(
                    "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                    (tenant_id,),
                ).fetchall()
            else:
                with borrow_connection(db_path) as c:
                    tx_rows = c.execute(
                        "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ?",
                        (tenant_id,),
                    ).fetchall()
                    s_rows = c.execute(
                        "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                        (tenant_id,),
                    ).fetchall()
            graph.adj.clear()
            for r in tx_rows:
                graph.add_edge(r["account_id"], r["counterparty_id"], int(r["ts"]))
            graph.sanctioned = frozenset(r["entity_id"] for r in s_rows)
            graph.sanction_epoch = ts.sanction_epoch
            graph.loaded = True
            return graph

        if graph.sanction_epoch != ts.sanction_epoch:
            if conn is not None:
                s_rows = conn.execute(
                    "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                    (tenant_id,),
                ).fetchall()
            else:
                with borrow_connection(db_path) as c:
                    s_rows = c.execute(
                        "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                        (tenant_id,),
                    ).fetchall()
            graph.sanctioned = frozenset(r["entity_id"] for r in s_rows)
            graph.sanction_epoch = ts.sanction_epoch
        return graph


def commit_graph_edges(db_path: str, tenant_id: str, edges: list[tuple[str, str, int]]) -> None:
    """仅在数据库事务 COMMIT 成功后，把本批交易边同步追加到内存传染图。"""
    if not edges:
        return
    ts = get_tenant_state(db_path, tenant_id)
    with ts.sanction_lock:
        graph: TenantContagionGraph | None = ts.sanction_cache
        if graph is None or not graph.loaded:
            return
        for u, v, e_ts in edges:
            graph.add_edge(u, v, e_ts)


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    *,
    extra_edges: list[tuple[str, str, int]] | None = None,
    conn: Any | None = None,
) -> int:
    """从交易两端出发执行最多 2 跳反向 BFS，返回三跳内制裁传染等级（0 表示安全，1..3 表示跳数）。"""
    graph = _ensure_graph_loaded(db_path, tenant_id, conn=conn)
    sanctioned = graph.sanctioned
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1

    win_start = ts - SLIDING_WINDOW_SECONDS
    adj = graph.adj

    # 仅针对本批未提交的少量先序边构建轻量覆盖邻接表，避免污染共享图
    extra_adj: dict[str, set[str]] | None = None
    if extra_edges:
        for eu, ev, ets in extra_edges:
            if win_start <= ets <= ts:
                if extra_adj is None:
                    extra_adj = {}
                extra_adj.setdefault(eu, set()).add(ev)
                extra_adj.setdefault(ev, set()).add(eu)

    # 从 {account_id, counterparty_id} 出发做最多 2 跳 BFS
    visited: set[str] = {account_id, counterparty_id}
    queue: deque[tuple[str, int]] = deque([(account_id, 0), (counterparty_id, 0)])

    while queue:
        curr, dist = queue.popleft()
        if dist >= 2:
            continue
        next_dist = dist + 1

        nbrs = adj.get(curr)
        if nbrs:
            for nxt, ts_list in nbrs.items():
                if nxt in visited:
                    continue
                if not graph.has_active_edge(ts_list, win_start, ts):
                    continue
                if nxt in sanctioned:
                    return next_dist + 1
                visited.add(nxt)
                if next_dist < 2:
                    queue.append((nxt, next_dist))

        if extra_adj is not None:
            e_nbrs = extra_adj.get(curr)
            if e_nbrs:
                for nxt in e_nbrs:
                    if nxt in visited:
                        continue
                    if nxt in sanctioned:
                        return next_dist + 1
                    visited.add(nxt)
                    if next_dist < 2:
                        queue.append((nxt, next_dist))

    return 0


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单（仅递增 sanction_epoch）。"""
    require_admin(caller)
    ent = str(entity_id or "").strip()
    if not ent:
        raise ValueError("entity_id is required")
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if active else 0
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, str(list_source or "CUSTOM"), act_val, now_ts),
        )
        conn.execute("COMMIT")

    ts = get_tenant_state(db_path, caller.tenant_id)
    with ts.sanction_lock:
        ts.sanction_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": list_source,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
