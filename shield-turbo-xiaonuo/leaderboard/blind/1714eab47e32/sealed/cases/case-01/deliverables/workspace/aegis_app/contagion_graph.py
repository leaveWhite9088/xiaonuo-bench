# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（3-Hop Contagion Graph）与名单管理模块。"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import get_db_connection
from .runtime import get_tenant_runtime


class TenantContagionState:
    """单租户活跃交易关联图内存态（支持 2 层端点局部 BFS 与批内事务原子提交）。"""

    __slots__ = ("tenant_id", "adj")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        # node -> list[(neighbor, ts)]
        self.adj: dict[str, list[tuple[str, int]]] = {}

    def add_edge(self, u: str, v: str, ts: int) -> None:
        self.adj.setdefault(u, []).append((v, ts))
        self.adj.setdefault(v, []).append((u, ts))

    def commit_edges(self, edges: list[tuple[str, str, int]]) -> None:
        for u, v, ts in edges:
            self.add_edge(u, v, ts)

    def compute_hop(
        self,
        sanctioned: frozenset[str],
        account_id: str,
        counterparty_id: str,
        ts: int,
        pending_adj: dict[str, list[tuple[str, int]]] | None = None,
    ) -> int:
        """从交易两端出发做最多 2 层局部 BFS，O(deg^2) 精确计算 1..3 跳制裁传染等级。"""
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1

        win_start = ts - SLIDING_WINDOW_SECONDS
        adj = self.adj
        p_adj = pending_adj or {}

        def _active_neighbors(node: str) -> set[str]:
            nbrs: set[str] = set()
            for nb, e_ts in adj.get(node, ()):
                if win_start <= e_ts <= ts:
                    nbrs.add(nb)
            for nb, e_ts in p_adj.get(node, ()):
                if win_start <= e_ts <= ts:
                    nbrs.add(nb)
            return nbrs

        # 第 1 层邻居（距离 1 -> hop = 2）
        frontier1: set[str] = set()
        for ep in (account_id, counterparty_id):
            nbrs = _active_neighbors(ep)
            if nbrs & sanctioned:
                return 2
            frontier1.update(nbrs)

        frontier1.discard(account_id)
        frontier1.discard(counterparty_id)
        if not frontier1:
            return 0

        # 第 2 层邻居（距离 2 -> hop = 3）
        visited = {account_id, counterparty_id} | frontier1
        for mid in frontier1:
            nbrs2 = _active_neighbors(mid)
            if nbrs2 & sanctioned:
                return 3
            # 不需要继续展开超过 2 层
            _ = visited

        return 0


def get_sanctioned_entities(db_path: str, tenant_id: str) -> frozenset[str]:
    rt = get_tenant_runtime(db_path, tenant_id)
    cached = rt.sanction_cache
    if cached is not None and cached[0] == rt.sanction_epoch:
        return cached[1]

    with rt.meta_lock:
        cached = rt.sanction_cache
        if cached is not None and cached[0] == rt.sanction_epoch:
            return cached[1]
        epoch = rt.sanction_epoch
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()
        s_set = frozenset(str(r["entity_id"]) for r in rows)
        rt.sanction_cache = (epoch, s_set)
        return s_set


def get_tenant_contagion_state(db_path: str, tenant_id: str) -> TenantContagionState:
    """获取或惰性初始化租户资金关联图内存态（需在 rt.tx_lock 内调用）。"""
    rt = get_tenant_runtime(db_path, tenant_id)
    cg: TenantContagionState | None = rt.contagion_state
    if cg is not None:
        return cg

    cg = TenantContagionState(tenant_id)
    with get_db_connection(db_path) as conn:
        for r in conn.execute(
            "SELECT account_id, counterparty_id, ts FROM transactions WHERE tenant_id = ?",
            (tenant_id,),
        ):
            cg.add_edge(str(r["account_id"]), str(r["counterparty_id"]), int(r["ts"]))
    rt.contagion_state = cg
    return cg


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示对应跳数）。"""
    sanctioned = get_sanctioned_entities(db_path, tenant_id)
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    rt = get_tenant_runtime(db_path, tenant_id)
    with rt.tx_lock:
        cg = get_tenant_contagion_state(db_path, tenant_id)
        return cg.compute_hop(sanctioned, account_id, counterparty_id, ts)


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单。"""
    require_admin(caller)
    ent = str(entity_id or "").strip()
    if not ent:
        raise ValueError("entity_id is required")
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if active else 0
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, str(list_source or "CUSTOM"), act_val, now_ts),
        )
        conn.execute("COMMIT")

    get_tenant_runtime(db_path, caller.tenant_id).bump_sanction_epoch()
    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": list_source,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
