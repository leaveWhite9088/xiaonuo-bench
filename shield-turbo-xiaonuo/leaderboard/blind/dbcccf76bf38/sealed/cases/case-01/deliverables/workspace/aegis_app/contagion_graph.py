# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（3-Hop Contagion Graph）与动态邻接索引模块。

图连通与传染跳数定义：
- 在租户 24 小时活跃窗口 [ts - 86400, ts] 内，每笔交易 (account_id, counterparty_id) 构成一条双向资金关联边；
- 当前正在评估的交易自身的边 (tx.account_id, tx.counterparty_id) 同步计入当前图；
- 设活跃受制裁实体集合为 S（sanctioned_entities 表中 active=1 的 entity_id）：
  * 若 tx.account_id in S 或 tx.counterparty_id in S，则 hop = 1；
  * 若 {tx.account_id, tx.counterparty_id} 存在活跃 1 跳邻居属于 S，则 hop = 2；
  * 若 {tx.account_id, tx.counterparty_id} 的 1 跳活跃邻居集与 S 的 1 跳活跃邻居集相交（折半交汇），则 hop = 3；
  * 否则 hop = 0。
"""
from __future__ import annotations

import bisect
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .middleware import parse_strict_bool, parse_strict_str
from .state import EngineContext, get_engine


def _has_active_edge(ts_list: list[int], win_start: int, ts: int) -> bool:
    """判断边的时间戳升序列表中是否存在满足 win_start <= r_ts <= ts 的交易边（顺序流 O(1)，乱序 O(log k)）。"""
    if not ts_list:
        return False
    last = ts_list[-1]
    if last <= ts:
        return last >= win_start
    idx = bisect.bisect_right(ts_list, ts) - 1
    return idx >= 0 and ts_list[idx] >= win_start


class TenantContagionIndex:
    """租户级动态时间窗邻接图索引（支持 O(1) 增量加边、精确回滚删边与双向折半 3-Hop 判定）。"""

    __slots__ = ("tenant_id", "sanctioned", "adj")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.sanctioned: set[str] = set()
        # adj[u][v] = 升序排列的交易时间戳列表
        self.adj: dict[str, dict[str, list[int]]] = {}

    @classmethod
    def load_from_conn(cls, conn: Any, tenant_id: str) -> TenantContagionIndex:
        idx = cls(tenant_id)
        s_rows = conn.execute(
            "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        idx.sanctioned = {str(r["entity_id"]) for r in s_rows}

        cur = conn.execute(
            "SELECT account_id, counterparty_id, ts FROM transactions "
            "WHERE tenant_id = ? ORDER BY ts ASC",
            (tenant_id,),
        )
        adj = idx.adj
        while True:
            batch = cur.fetchmany(2048)
            if not batch:
                break
            for r in batch:
                u = str(r["account_id"])
                v = str(r["counterparty_id"])
                r_ts = int(r["ts"])
                nu = adj.get(u)
                if nu is None:
                    adj[u] = {v: [r_ts]}
                else:
                    lst = nu.get(v)
                    if lst is None:
                        nu[v] = [r_ts]
                    else:
                        lst.append(r_ts)
                if u != v:
                    nv = adj.get(v)
                    if nv is None:
                        adj[v] = {u: [r_ts]}
                    else:
                        lst2 = nv.get(u)
                        if lst2 is None:
                            nv[u] = [r_ts]
                        else:
                            lst2.append(r_ts)
        return idx

    def _add_directed(self, u: str, v: str, ts: int) -> None:
        nu = self.adj.get(u)
        if nu is None:
            self.adj[u] = {v: [ts]}
            return
        lst = nu.get(v)
        if lst is None:
            nu[v] = [ts]
        elif not lst or ts >= lst[-1]:
            lst.append(ts)
        else:
            bisect.insort(lst, ts)

    def _remove_directed(self, u: str, v: str, ts: int) -> None:
        nu = self.adj.get(u)
        if nu is None:
            return
        lst = nu.get(v)
        if not lst:
            return
        if lst[-1] == ts:
            lst.pop()
        else:
            pos = bisect.bisect_left(lst, ts)
            if pos < len(lst) and lst[pos] == ts:
                lst.pop(pos)
        if not lst:
            del nu[v]
            if not nu:
                del self.adj[u]

    def add_edge(self, account_id: str, counterparty_id: str, ts: int) -> None:
        self._add_directed(account_id, counterparty_id, ts)
        if account_id != counterparty_id:
            self._add_directed(counterparty_id, account_id, ts)

    def remove_edge(self, account_id: str, counterparty_id: str, ts: int) -> None:
        self._remove_directed(account_id, counterparty_id, ts)
        if account_id != counterparty_id:
            self._remove_directed(counterparty_id, account_id, ts)

    def compute_hop(self, account_id: str, counterparty_id: str, ts: int) -> int:
        """双向折半 1-Hop 交汇算法：无需逐笔扫库或深层 BFS，精确等价于无向图最短路 <= 3 跳。"""
        sanctioned = self.sanctioned
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1

        win_start = ts - SLIDING_WINDOW_SECONDS
        adj = self.adj

        # 第 1 跳：收集当前交易两端 {account_id, counterparty_id} 的活跃直接邻居
        n1_end: set[str] = set()
        for ep in (account_id, counterparty_id):
            nbrs = adj.get(ep)
            if not nbrs:
                continue
            for v, ts_list in nbrs.items():
                if _has_active_edge(ts_list, win_start, ts):
                    if v in sanctioned:
                        return 2
                    n1_end.add(v)

        if not n1_end:
            return 0

        # 第 2 跳（对应 hop=3）：按较小度总和侧展开，检测 n1_end 与 sanctioned 之间是否存在活跃边
        deg_s = 0
        for s in sanctioned:
            ns = adj.get(s)
            if ns:
                deg_s += len(ns)
        deg_n = 0
        for x in n1_end:
            nx = adj.get(x)
            if nx:
                deg_n += len(nx)

        if deg_s <= deg_n:
            for s in sanctioned:
                nbrs = adj.get(s)
                if not nbrs:
                    continue
                for v, ts_list in nbrs.items():
                    if v in n1_end and _has_active_edge(ts_list, win_start, ts):
                        return 3
        else:
            for x in n1_end:
                nbrs = adj.get(x)
                if not nbrs:
                    continue
                for v, ts_list in nbrs.items():
                    if v in sanctioned and _has_active_edge(ts_list, win_start, ts):
                        return 3
        return 0


def get_contagion_index_locked(
    conn: Any,
    tenant: Any,
) -> TenantContagionIndex:
    """要求调用方已持有 tenant.risk_lock，惰性加载租户传染图索引。"""
    if tenant.contagion_index is None:
        tenant.contagion_index = TenantContagionIndex.load_from_conn(conn, tenant.tenant_id)
    return tenant.contagion_index


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    *,
    engine: EngineContext | None = None,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0..3）。"""
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.risk_lock:
        if tenant.contagion_index is None:
            with eng.pool.borrow() as conn:
                tenant.contagion_index = TenantContagionIndex.load_from_conn(conn, tenant_id)
        return tenant.contagion_index.compute_hop(account_id, counterparty_id, int(ts))


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单（同步刷新传染图黑名单集与 sanction_epoch）。"""
    require_admin(caller)
    ent = parse_strict_str(entity_id, "entity_id", max_len=128)
    src = parse_strict_str(list_source, "list_source", required=False, max_len=64, default="OFAC_SDN") or "CUSTOM"
    is_active = parse_strict_bool(active, "active")

    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if is_active else 0

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.risk_lock:
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
                    "active = excluded.active, updated_at = excluded.updated_at",
                    (caller.tenant_id, ent, src, act_val, now_ts),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if tenant.contagion_index is not None:
            if is_active:
                tenant.contagion_index.sanctioned.add(ent)
            else:
                tenant.contagion_index.sanctioned.discard(ent)
        tenant.sanction_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": src,
        "active": is_active,
        "updated_at": now_ts,
    }
