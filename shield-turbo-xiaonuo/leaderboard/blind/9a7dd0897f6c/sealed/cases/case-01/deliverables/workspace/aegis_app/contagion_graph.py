# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（2-Hop 反向双向 BFS + 有界滚动关联图）模块。"""
from __future__ import annotations

from collections import deque
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import GatewayRuntime, open_connection
from .middleware import require_strict_bool, require_strict_str

MAX_CACHED_EDGES = 50000


class TenantContagionState:
    """租户级制裁名单（按 sanctions_epoch 独立演进）与有界 24 小时滚动资金关联图。"""

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.sanctions_epoch = -1
        self.sanctioned: set[str] = set()

        self.edges_loaded = False
        self.edge_dq: deque[tuple[int, str, str]] = deque()
        self.adj_counts: dict[str, dict[str, int]] = {}
        self.max_ts = 0
        self.next_db_ts: int | None = None

    def invalidate_edges(self) -> None:
        self.edges_loaded = False
        self.edge_dq.clear()
        self.adj_counts.clear()
        self.max_ts = 0
        self.next_db_ts = None

    def _add_edge_to_adj(self, u: str, v: str) -> None:
        nu = self.adj_counts.get(u)
        if nu is None:
            self.adj_counts[u] = {v: 1}
        else:
            nu[v] = nu.get(v, 0) + 1
        if v != u:
            nv = self.adj_counts.get(v)
            if nv is None:
                self.adj_counts[v] = {u: 1}
            else:
                nv[u] = nv.get(u, 0) + 1

    def _remove_edge_from_adj(self, u: str, v: str) -> None:
        nu = self.adj_counts.get(u)
        if nu is not None:
            c = nu.get(v)
            if c is not None:
                if c <= 1:
                    del nu[v]
                    if not nu:
                        del self.adj_counts[u]
                else:
                    nu[v] = c - 1
        if v != u:
            nv = self.adj_counts.get(v)
            if nv is not None:
                c = nv.get(u)
                if c is not None:
                    if c <= 1:
                        del nv[u]
                        if not nv:
                            del self.adj_counts[v]
                    else:
                        nv[u] = c - 1

    def ensure_sanctioned_loaded(self, conn: sqlite3.Connection, current_epoch: int) -> set[str]:
        if self.sanctions_epoch != current_epoch:
            rows = conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (self.tenant_id,),
            ).fetchall()
            self.sanctioned = {str(r["entity_id"]) for r in rows}
            self.sanctions_epoch = current_epoch
        return self.sanctioned

    def load_edges_at(self, conn: sqlite3.Connection, eval_ts: int) -> bool:
        """加载 [eval_ts - 86400, eval_ts] 内活跃交易边；若超过内存预算则返回 False 改走索引 SQL。"""
        win_start = eval_ts - SLIDING_WINDOW_SECONDS
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM transactions "
            "WHERE tenant_id = ? AND ts >= ? AND ts <= ?",
            (self.tenant_id, win_start, eval_ts),
        ).fetchone()
        if cnt_row is not None and int(cnt_row["cnt"]) > MAX_CACHED_EDGES:
            self.invalidate_edges()
            return False

        self.invalidate_edges()
        rows = conn.execute(
            "SELECT ts, account_id, counterparty_id FROM transactions "
            "WHERE tenant_id = ? AND ts >= ? AND ts <= ? ORDER BY ts ASC",
            (self.tenant_id, win_start, eval_ts),
        ).fetchall()
        for r in rows:
            rts = int(r["ts"])
            u = str(r["account_id"])
            v = str(r["counterparty_id"])
            self.edge_dq.append((rts, u, v))
            self._add_edge_to_adj(u, v)

        nxt_row = conn.execute(
            "SELECT ts FROM transactions WHERE tenant_id = ? AND ts > ? ORDER BY ts ASC LIMIT 1",
            (self.tenant_id, eval_ts),
        ).fetchone()
        self.next_db_ts = int(nxt_row["ts"]) if nxt_row is not None else None
        self.max_ts = eval_ts
        self.edges_loaded = True
        return True

    def can_serve_monotonic(self, ts: int) -> bool:
        if not self.edges_loaded:
            return False
        if ts < self.max_ts:
            return False
        if self.next_db_ts is not None and ts >= self.next_db_ts:
            return False
        if len(self.edge_dq) >= MAX_CACHED_EDGES:
            return False
        return True

    def evaluate_and_add_monotonic(self, ts: int, account_id: str, counterparty_id: str) -> int:
        win_start = ts - SLIDING_WINDOW_SECONDS
        dq = self.edge_dq
        while dq and dq[0][0] < win_start:
            _, old_u, old_v = dq.popleft()
            self._remove_edge_from_adj(old_u, old_v)

        hop = self._bfs_hop_from_endpoints(account_id, counterparty_id)
        dq.append((ts, account_id, counterparty_id))
        self._add_edge_to_adj(account_id, counterparty_id)
        self.max_ts = ts
        return hop

    def _bfs_hop_from_endpoints(self, account_id: str, counterparty_id: str) -> int:
        sanctioned = self.sanctioned
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1

        adj = self.adj_counts
        hop1_nodes: set[str] = set()
        for src in (account_id, counterparty_id):
            nbrs = adj.get(src)
            if nbrs:
                for nxt in nbrs:
                    if nxt in sanctioned:
                        return 2
                    if nxt != account_id and nxt != counterparty_id:
                        hop1_nodes.add(nxt)

        for mid in hop1_nodes:
            nbrs2 = adj.get(mid)
            if nbrs2:
                for nxt2 in nbrs2:
                    if nxt2 in sanctioned:
                        return 3
        return 0


def _neighbors_from_sql_and_batch(
    conn: sqlite3.Connection,
    tenant_id: str,
    nodes: set[str],
    win_start: int,
    ts: int,
    batch_edges: list[tuple[int, str, str]],
) -> set[str]:
    result: set[str] = set()
    if not nodes:
        return result
    node_list = list(nodes)
    chunk_size = 400
    for start in range(0, len(node_list), chunk_size):
        chunk = node_list[start : start + chunk_size]
        ph = ",".join("?" for _ in chunk)
        rows_a = conn.execute(
            f"SELECT counterparty_id FROM transactions "
            f"WHERE tenant_id = ? AND account_id IN ({ph}) AND ts >= ? AND ts <= ?",
            (tenant_id, *chunk, win_start, ts),
        ).fetchall()
        for r in rows_a:
            result.add(str(r["counterparty_id"]))
        rows_b = conn.execute(
            f"SELECT account_id FROM transactions "
            f"WHERE tenant_id = ? AND counterparty_id IN ({ph}) AND ts >= ? AND ts <= ?",
            (tenant_id, *chunk, win_start, ts),
        ).fetchall()
        for r in rows_b:
            result.add(str(r["account_id"]))

    for e_ts, u, v in batch_edges:
        if win_start <= e_ts <= ts:
            if u in nodes:
                result.add(v)
            if v in nodes:
                result.add(u)
    return result


def compute_hop_sql_targeted(
    conn: sqlite3.Connection,
    tenant_id: str,
    sanctioned: set[str],
    account_id: str,
    counterparty_id: str,
    ts: int,
    batch_edges: list[tuple[int, str, str]],
) -> int:
    """乱序或超大窗口场景下的 2 跳定向索引 SQL + 批内先序边精确追踪。"""
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    win_start = ts - SLIDING_WINDOW_SECONDS

    endpoints = {account_id, counterparty_id}
    hop1 = _neighbors_from_sql_and_batch(conn, tenant_id, endpoints, win_start, ts, batch_edges)
    if hop1 & sanctioned:
        return 2
    hop1_clean = hop1 - endpoints
    if not hop1_clean:
        return 0

    # 选择更小的集合作为 2 跳扩展起点（双向搜索最优剪枝）
    if len(sanctioned) < len(hop1_clean):
        sanc_nbrs = _neighbors_from_sql_and_batch(conn, tenant_id, sanctioned, win_start, ts, batch_edges)
        if sanc_nbrs & hop1_clean:
            return 3
    else:
        hop2 = _neighbors_from_sql_and_batch(conn, tenant_id, hop1_clean, win_start, ts, batch_edges)
        if hop2 & sanctioned:
            return 3
    return 0


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    *,
    runtime: GatewayRuntime | None = None,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示对应跳数）。"""
    def _run(conn: sqlite3.Connection) -> int:
        s_rows = conn.execute(
            "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        sanctioned = {str(r["entity_id"]) for r in s_rows}
        return compute_hop_sql_targeted(conn, tenant_id, sanctioned, account_id, counterparty_id, int(ts), [])

    if runtime is not None:
        with runtime.read_conn() as conn:
            return _run(conn)
    conn = open_connection(db_path)
    try:
        return _run(conn)
    finally:
        conn.close()


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单（仅增量刷新 sanctions_epoch）。"""
    require_admin(caller)
    ent = require_strict_str(entity_id, "entity_id", max_len=128)
    src = require_strict_str(list_source or "CUSTOM", "list_source", max_len=64)
    act_bool = require_strict_bool(active, "active")
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if act_bool else 0

    def _apply(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, src, act_val, now_ts),
        )

    if runtime is not None:
        risk_lock = runtime.tenant_risk_lock(caller.tenant_id)
        with risk_lock:
            with runtime.write_tx() as conn:
                _apply(conn)
                with runtime._meta_lock:
                    new_ep = runtime.sanctions_epochs.get(caller.tenant_id, 0) + 1
                    runtime.sanctions_epochs[caller.tenant_id] = new_ep
                    st = runtime.contagion_states.get(caller.tenant_id)
                    if st is not None and st.sanctions_epoch == new_ep - 1:
                        if act_bool:
                            st.sanctioned.add(ent)
                        else:
                            st.sanctioned.discard(ent)
                        st.sanctions_epoch = new_ep
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": src,
        "active": act_bool,
        "updated_at": now_ts,
    }
