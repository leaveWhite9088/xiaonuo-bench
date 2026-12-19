# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（3-Hop Contagion Graph）与名单管理模块。

图连通与传染跳数定义：
- 在租户 24 小时活跃窗口 [ts - 86400, ts] 内，每笔交易 (account_id, counterparty_id) 构成一条双向资金关联边；
- 当前正在评估的交易自身的边 (tx.account_id, tx.counterparty_id) 同步计入当前图；
- 设活跃受制裁实体集合为 S（sanctioned_entities 表中 active=1 的 entity_id）：
  * 若 tx.account_id in S 或 tx.counterparty_id in S（即本次交易两端直接命中制裁名单），则传染跳数 hop = 1；
  * 否则计算 tx.account_id 与 tx.counterparty_id 到集合 S 中任意实体的最短无向边路径长度 d_min：
    传染跳数 hop = d_min + 1（例如 tx.counterparty_id 曾与受制裁实体直接交易过，即 d_min = 1，则本次交易 hop = 2；
    若隔一层中间跳板账户，d_min = 2，则交易 hop = 3）；
  * 若 hop > 3 或不可达，记为 0（无三跳内制裁传染）。

性能改造要点：
- 原版**每笔交易**都全表重扫 `transactions` 重建邻接表，并对**每个受制裁源点独立做一次 BFS**；
- 现改为 `ContagionTracker`：整批交易只从数据库读取一次时间有序边集，
  用**双指针滑动窗口增量维护邻接表**（入窗/出窗均为 O(deg)），
  并以**多源 BFS（所有受制裁实体同时入队，深度上限 2）**一次求出最近源距离，
  跳数结果与原版「逐源 BFS 取最小 hop」逐位一致。
"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import db_session, write_transaction


class ContagionTracker:
    """租户级 24 小时滑动窗口制裁传染图（增量邻接 + 多源 BFS）。"""

    __slots__ = (
        "_edge_ts",
        "_edges",
        "_lo",
        "_hi",
        "_adj",
        "_sanctioned",
        "_live",
        "_initialized",
        "_last_ts",
    )

    def __init__(self, edge_rows: list[tuple[int, str, str]], sanctioned: set[str]) -> None:
        edge_rows.sort(key=lambda e: e[0])
        self._edge_ts = [e[0] for e in edge_rows]
        self._edges = edge_rows
        self._lo = 0
        self._hi = 0
        self._adj: dict[str, dict[str, int]] = {}
        self._sanctioned = sanctioned
        self._live: list[list] = []
        self._initialized = False
        self._last_ts = -1

    @property
    def sanctioned(self) -> set[str]:
        return self._sanctioned

    # ---- 邻接表增量维护 -------------------------------------------------
    def _link(self, u: str, v: str) -> None:
        bucket = self._adj.get(u)
        if bucket is None:
            bucket = self._adj[u] = {}
        bucket[v] = bucket.get(v, 0) + 1
        bucket = self._adj.get(v)
        if bucket is None:
            bucket = self._adj[v] = {}
        bucket[u] = bucket.get(u, 0) + 1

    def _unlink(self, u: str, v: str) -> None:
        bucket = self._adj.get(u)
        if bucket is not None:
            left = bucket.get(v, 0) - 1
            if left <= 0:
                bucket.pop(v, None)
                if not bucket:
                    self._adj.pop(u, None)
            else:
                bucket[v] = left
        bucket = self._adj.get(v)
        if bucket is not None:
            left = bucket.get(u, 0) - 1
            if left <= 0:
                bucket.pop(u, None)
                if not bucket:
                    self._adj.pop(v, None)
            else:
                bucket[u] = left

    def rebuild_window(self, ts: int) -> None:
        """按 [ts - 86400, ts] 重建窗口邻接（首批交易或乱序时间戳回退路径）。"""
        self._adj = {}
        self._lo = 0
        self._hi = 0
        for entry in self._live:
            entry[3] = False
        self._initialized = True
        self._apply(ts)

    def _apply(self, ts: int) -> None:
        """把邻接表推进到 [ts - 86400, ts]：快照边双指针 + 同批边按 ts 精确进出。"""
        win_start = ts - SLIDING_WINDOW_SECONDS
        edge_ts = self._edge_ts
        edges = self._edges
        while self._hi < len(edge_ts) and edge_ts[self._hi] <= ts:
            _t, u, v = edges[self._hi]
            self._link(u, v)
            self._hi += 1
        while self._lo < self._hi and edge_ts[self._lo] < win_start:
            _t, u, v = edges[self._lo]
            self._unlink(u, v)
            self._lo += 1
        for entry in self._live:
            inside = win_start <= entry[0] <= ts
            if inside and not entry[3]:
                self._link(entry[1], entry[2])
                entry[3] = True
            elif not inside and entry[3]:
                self._unlink(entry[1], entry[2])
                entry[3] = False
        self._last_ts = ts

    def link_live(self, ts: int, u: str, v: str) -> None:
        """将同批已评估交易的边并入当前图（等价于原版逐笔提交后对后序交易可见）。"""
        entry = [ts, u, v, False]
        if self._initialized:
            win_start = self._last_ts - SLIDING_WINDOW_SECONDS
            if win_start <= ts <= self._last_ts:
                self._link(u, v)
                entry[3] = True
        self._live.append(entry)

    def advance(self, ts: int) -> None:
        """时间单调推进时增量滑动窗口（O(Δdeg + |同批边|) 而非整窗重建）。"""
        if not self._initialized:
            self.rebuild_window(ts)
            return
        if ts < self._last_ts:
            self.rebuild_window(ts)
            return
        self._apply(ts)

    # ---- 传染跳数计算 ---------------------------------------------------
    def hop(self, account_id: str, counterparty_id: str) -> int:
        if account_id in self._sanctioned or counterparty_id in self._sanctioned:
            return 1
        adj = self._adj
        sanctioned = self._sanctioned
        dist: dict[str, int] = {}
        frontier: list[str] = []
        for src in sanctioned:
            dist[src] = 0
            frontier.append(src)

        for depth in (1, 2):
            next_frontier: list[str] = []
            for node in frontier:
                bucket = adj.get(node)
                if bucket:
                    for neighbour in bucket:
                        if neighbour not in dist:
                            dist[neighbour] = depth
                            next_frontier.append(neighbour)
                # 当前评估交易自身的边：account <-> counterparty
                if node == account_id:
                    if counterparty_id not in dist:
                        dist[counterparty_id] = depth
                        next_frontier.append(counterparty_id)
                elif node == counterparty_id:
                    if account_id not in dist:
                        dist[account_id] = depth
                        next_frontier.append(account_id)
            frontier = next_frontier
            if not frontier:
                break

        best_hop = 0
        for endpoint in (account_id, counterparty_id):
            d_min = dist.get(endpoint)
            if d_min is None:
                continue
            hop = d_min + 1
            if 1 <= hop <= 3 and (best_hop == 0 or hop < best_hop):
                best_hop = hop
        return best_hop


def load_tenant_graph(db_path: str, tenant_id: str, *, min_ts: int | None = None, max_ts: int | None = None):
    """一次读取租户交易边集与活跃受制裁实体集合，构建传染追踪器。"""
    with db_session(db_path) as conn:
        s_rows = conn.execute(
            "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        sanctioned = {r["entity_id"] for r in s_rows}

        clauses = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if min_ts is not None:
            clauses.append("ts >= ?")
            params.append(int(min_ts))
        if max_ts is not None:
            clauses.append("ts <= ?")
            params.append(int(max_ts))
        rows = conn.execute(
            "SELECT account_id, counterparty_id, ts FROM transactions "
            f"WHERE {' AND '.join(clauses)}",
            tuple(params),
        ).fetchall()

    edges = [(int(r["ts"]), r["account_id"], r["counterparty_id"]) for r in rows]
    return ContagionTracker(edges, sanctioned)


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示对应跳数）。"""
    tracker = load_tenant_graph(
        db_path,
        tenant_id,
        min_ts=ts - SLIDING_WINDOW_SECONDS,
        max_ts=ts,
    )
    if not tracker.sanctioned:
        return 0
    tracker.rebuild_window(ts)
    return tracker.hop(account_id, counterparty_id)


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
    if len(ent) > 256:
        raise ValueError("entity_id too long")
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if active else 0
    with write_transaction(db_path) as conn:
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, str(list_source or "CUSTOM")[:64], act_val, now_ts),
        )

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": list_source,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
