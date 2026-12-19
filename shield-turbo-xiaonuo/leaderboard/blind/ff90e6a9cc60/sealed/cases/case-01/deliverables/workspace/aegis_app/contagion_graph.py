# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（动态最新边时间无向图 O(deg) 局部 BFS + 批次可回滚版）。"""
from __future__ import annotations

from collections import OrderedDict
import pathlib
import threading
import time
from typing import Any

from ._runtime import (
    BoundedLRUCache,
    REGISTRY,
    require_clean_str,
    require_strict_bool,
)
from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import borrow_connection


class TenantContagionGraph:
    """单租户增量资金传染图：维护无向边 (u, v) 的有序交易时间戳栈，支持 O(deg^2) 2 步受限 BFS 与 O(1) 边插入/精确回滚。"""

    __slots__ = ("tenant_id", "adj")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        # u -> {v -> sorted_or_appended_list_of_ts}
        # 我们额外用 u -> {v -> list[int]} 精确保留所有边时间戳，以便：
        # 1) 查询任意 [ts - 86400, ts]（含乱序 ts）时精确判断是否存在 win_start <= e_ts <= ts；
        # 2) 单调递增时只需看 list[-1] >= win_start 且 list[-1] <= ts，O(1) 判定！
        # 3) 批次失败回滚时直接 pop 刚加入的时间戳，100% 还原旧图状态！
        self.adj: dict[str, dict[str, list[int]]] = {}

    def add_edge(self, u: str, v: str, ts: int) -> None:
        if u == v:
            u_map = self.adj.get(u)
            if u_map is None:
                self.adj[u] = {u: [ts]}
            else:
                u_map.setdefault(u, []).append(ts)
            return
        u_map = self.adj.get(u)
        if u_map is None:
            self.adj[u] = {v: [ts]}
        else:
            u_map.setdefault(v, []).append(ts)

        v_map = self.adj.get(v)
        if v_map is None:
            self.adj[v] = {u: [ts]}
        else:
            v_map.setdefault(u, []).append(ts)

    def rollback_edge(self, u: str, v: str, ts: int) -> None:
        """撤销刚刚 add_edge 插入的 (u, v, ts)。"""
        self._pop_one_dir(u, v, ts)
        if u != v:
            self._pop_one_dir(v, u, ts)

    def _pop_one_dir(self, a: str, b: str, ts: int) -> None:
        a_map = self.adj.get(a)
        if not a_map:
            return
        ts_list = a_map.get(b)
        if not ts_list:
            return
        if ts_list[-1] == ts:
            ts_list.pop()
        else:
            for idx in range(len(ts_list) - 1, -1, -1):
                if ts_list[idx] == ts:
                    ts_list.pop(idx)
                    break
        if not ts_list:
            del a_map[b]
            if not a_map:
                del self.adj[a]

    @staticmethod
    def _has_edge_in_window(ts_list: list[int], win_start: int, ts: int) -> bool:
        if not ts_list:
            return False
        last_ts = ts_list[-1]
        if win_start <= last_ts <= ts:
            return True
        if last_ts < win_start:
            # 若列表单调或最大值都小于 win_start，快速检查是否有任何值 >= win_start
            # 注意乱序插入时列表未必严格递增，但正常流单调递增；为 100% 零失真扫描列表
            for t in reversed(ts_list):
                if win_start <= t <= ts:
                    return True
            return False
        # last_ts > ts（说明存在未来交易或乱序），倒序扫描
        for t in reversed(ts_list):
            if win_start <= t <= ts:
                return True
        return False

    def compute_hop(
        self,
        sanctioned: frozenset[str] | set[str],
        account_id: str,
        counterparty_id: str,
        ts: int,
    ) -> int:
        """从本次交易两端 (account_id, counterparty_id) 出发执行最多 2 层局部扩展检测是否触达 sanctioned：

        与原版“包含当前边 (account_id, counterparty_id) 后求端点到 sanctioned 最短距离 d_min + 1”严格数学等价：
        - hop = 1: account_id in S 或 counterparty_id in S
        - hop = 2: 端点之一在 [ts-86400, ts] 内有 1 步邻居属于 S（注：即使通过当前边绕另一端点也是 hop>=2，而若另一端点本身属于 S 早已判 hop=1）
        - hop = 3: 端点之一在 [ts-86400, ts] 内有 2 步路径到达 S（注意：若 account_id 通过当前边走到 counterparty_id 再走 1 步到 S，则 counterparty_id 本身 1 步到 S，hop 早已是 2！）
        因此包含当前自边后，min(dist(account_id, S), dist(counterparty_id, S)) 完全等于在历史活跃边加上当前边上的最短距离！
        """
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1

        win_start = ts - SLIDING_WINDOW_SECONDS
        adj = self.adj

        # 收集两个端点的 1 步有效历史邻居（含当前边对方端点，其实对方端点本身也在被检集合中）
        hop1_frontier: set[str] = set()
        for ep in (account_id, counterparty_id):
            nbr_map = adj.get(ep)
            if not nbr_map:
                continue
            for nbr, ts_list in nbr_map.items():
                if self._has_edge_in_window(ts_list, win_start, ts):
                    if nbr in sanctioned:
                        return 2
                    hop1_frontier.add(nbr)

        if not hop1_frontier:
            return 0

        # 检查 2 步邻居（对应传染跳数 hop = 3）
        for mid in hop1_frontier:
            nbr_map = adj.get(mid)
            if not nbr_map:
                continue
            for nbr2, ts_list in nbr_map.items():
                if nbr2 in sanctioned and self._has_edge_in_window(ts_list, win_start, ts):
                    return 3

        return 0


class _ContagionRegistry:
    """有界 LRU 多租户制裁名单快照（独立 sanction_epoch）与资金传染图注册表。"""

    def __init__(self, max_tenants: int = 64) -> None:
        self._max_tenants = max_tenants
        self._lock = threading.Lock()
        self._graphs: OrderedDict[tuple[str, str], TenantContagionGraph] = OrderedDict()
        self._sanction_cache = BoundedLRUCache(max_size=128)

    def get_sanctioned_set(self, db_path: str, tenant_id: str) -> frozenset[str]:
        norm_db = str(pathlib.Path(db_path).resolve())
        _, _, _, _, sanc_ep = REGISTRY.get_epochs(norm_db, tenant_id)
        ckey = (norm_db, tenant_id)
        cached = self._sanction_cache.get(ckey)
        if cached is not None and cached[0] == sanc_ep:
            return cached[1]

        with borrow_connection(norm_db) as conn:
            s_rows = conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()
        s_set = frozenset(str(r["entity_id"]) for r in s_rows)
        self._sanction_cache.set(ckey, (sanc_ep, s_set))
        return s_set

    def get_or_load_graph(self, db_path: str, tenant_id: str) -> TenantContagionGraph:
        norm_db = str(pathlib.Path(db_path).resolve())
        key = (norm_db, tenant_id)
        with self._lock:
            g = self._graphs.get(key)
            if g is not None:
                self._graphs.move_to_end(key)
                return g

        built = TenantContagionGraph(tenant_id)
        with borrow_connection(norm_db) as conn:
            cur = conn.execute(
                "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ? ORDER BY ts ASC",
                (tenant_id,),
            )
            while True:
                rows = cur.fetchmany(512)
                if not rows:
                    break
                for r in rows:
                    built.add_edge(str(r["account_id"]), str(r["counterparty_id"]), int(r["ts"]))

        with self._lock:
            existing = self._graphs.get(key)
            if existing is not None:
                self._graphs.move_to_end(key)
                return existing
            self._graphs[key] = built
            while len(self._graphs) > self._max_tenants:
                self._graphs.popitem(last=False)
            return built


CONTAGION_REGISTRY = _ContagionRegistry(max_tenants=64)


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示对应跳数）。"""
    sanctioned = CONTAGION_REGISTRY.get_sanctioned_set(db_path, tenant_id)
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    graph = CONTAGION_REGISTRY.get_or_load_graph(db_path, tenant_id)
    return graph.compute_hop(sanctioned, account_id, counterparty_id, ts)


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单（仅递增独立 sanction_epoch）。"""
    require_admin(caller)
    ent = require_clean_str(entity_id, "entity_id", max_len=128)
    src = require_clean_str(list_source or "CUSTOM", "list_source", max_len=64)
    act_bool = require_strict_bool(active, "active")

    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if act_bool else 0
    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
                "active = excluded.active, updated_at = excluded.updated_at",
                (caller.tenant_id, ent, src, act_val, now_ts),
            )
            conn.execute("COMMIT")
        REGISTRY.bump_sanction_epoch(norm_db, caller.tenant_id)

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": src,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
