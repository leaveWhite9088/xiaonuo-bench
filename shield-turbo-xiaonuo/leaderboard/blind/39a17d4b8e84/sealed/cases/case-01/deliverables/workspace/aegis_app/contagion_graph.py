# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（索引区间查询 + 双向最小前沿 BFS）与名单管理模块。"""
from __future__ import annotations

import time
from typing import Any, Callable

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import open_connection
from .runtime import compute_hop_from_adj
from .validators import parse_strict_bool, parse_strict_str


def compute_sanction_hop_exact_sql(
    conn: Any,
    tenant_id: str,
    sanctioned: set[str],
    account_id: str,
    counterparty_id: str,
    ts: int,
    extra_edges: list[tuple[int, str, str]] | None = None,
) -> int:
    """乱序时间戳或独立调用下的精确 3 跳制裁传染计算（使用复合索引精准取 24h 邻边）。"""
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    win_start = ts - SLIDING_WINDOW_SECONDS
    adj: dict[str, set[str]] = {}

    def _add(u: str, v: str) -> None:
        adj.setdefault(u, set()).add(v)
        adj.setdefault(v, set()).add(u)

    def _load_neighbors(nodes: set[str]) -> None:
        if not nodes:
            return
        node_list = list(nodes)
        for i in range(0, len(node_list), 200):
            chunk = node_list[i : i + 200]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT account_id, counterparty_id FROM transactions "
                f"WHERE tenant_id = ? AND ts >= ? AND ts <= ? AND account_id IN ({ph})",
                (tenant_id, win_start, ts, *chunk),
            ).fetchall():
                _add(r["account_id"], r["counterparty_id"])
            for r in conn.execute(
                f"SELECT account_id, counterparty_id FROM transactions "
                f"WHERE tenant_id = ? AND ts >= ? AND ts <= ? AND counterparty_id IN ({ph})",
                (tenant_id, win_start, ts, *chunk),
            ).fetchall():
                _add(r["account_id"], r["counterparty_id"])

    if extra_edges:
        for e_ts, e_u, e_v in extra_edges:
            if win_start <= e_ts <= ts:
                _add(e_u, e_v)

    _load_neighbors({account_id, counterparty_id})
    nu = adj.get(account_id)
    nv = adj.get(counterparty_id)
    if (nu and any(x in sanctioned for x in nu)) or (nv and any(x in sanctioned for x in nv)):
        return 2

    # 3 跳：从较小集合（{u, v} 的 1 跳邻居 vs sanctioned）展开一步
    uv_nbrs: set[str] = set()
    if nu:
        uv_nbrs.update(nu)
    if nv:
        uv_nbrs.update(nv)
    uv_nbrs.discard(account_id)
    uv_nbrs.discard(counterparty_id)
    if not uv_nbrs:
        return 0

    if len(uv_nbrs) <= len(sanctioned):
        _load_neighbors(uv_nbrs)
        for m in uv_nbrs:
            mn = adj.get(m)
            if mn and any(x in sanctioned for x in mn):
                return 3
    else:
        _load_neighbors(sanctioned)
        for s in sanctioned:
            sn = adj.get(s)
            if sn and any(m in uv_nbrs for m in sn):
                return 3
    return 0


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    *,
    runtime: Any | None = None,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3 表示对应跳数）。"""
    if runtime is not None:
        sanctioned = runtime.get_sanctioned_snapshot(tenant_id)
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1
        with runtime.read_conn() as conn:
            return compute_sanction_hop_exact_sql(conn, tenant_id, sanctioned, account_id, counterparty_id, int(ts))

    conn = open_connection(db_path, read_only=True)
    try:
        sanctioned = {
            r["entity_id"]
            for r in conn.execute(
                "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()
        }
        return compute_sanction_hop_exact_sql(conn, tenant_id, sanctioned, account_id, counterparty_id, int(ts))
    finally:
        conn.close()


def manage_sanctioned_entity(
    db_path: str,
    caller: CallerContext,
    *,
    entity_id: str,
    list_source: str = "OFAC_SDN",
    active: bool = True,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """由合规管理员实时新增、激活或移除租户受制裁实体黑名单。"""
    require_admin(caller)
    ent = parse_strict_str(entity_id, "entity_id", max_len=128)
    src = parse_strict_str(list_source, "list_source", default="OFAC_SDN", max_len=64)
    clean_active = parse_strict_bool(active, "active", default=True)
    now_ts = int(caller.request_ts or int(time.time()))
    act_val = 1 if clean_active else 0

    def _apply(conn: Any) -> None:
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, src, act_val, now_ts),
        )

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [
            lambda: runtime.update_sanctioned_entity(caller.tenant_id, ent, active=clean_active)
        ]
        with runtime.write_transaction(on_commit=callbacks) as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            _apply(conn)
            conn.commit()
        finally:
            conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": src,
        "active": clean_active,
        "updated_at": now_ts,
    }
