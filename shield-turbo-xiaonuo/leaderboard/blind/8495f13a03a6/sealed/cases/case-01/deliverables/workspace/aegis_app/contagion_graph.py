# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（3-Hop Contagion Graph）与名单管理模块。

图连通与传染跳数定义：
- 在租户 24 小时活跃窗口 [ts - 86400, ts] 内，每笔交易 (account_id, counterparty_id) 构成一条双向资金关联边；
- 当前正在评估的交易自身的边 (tx.account_id, tx.counterparty_id) 同步计入当前图；
- 设活跃受制裁实体集合为 S（sanctioned_entities 表中 active=1 的 entity_id）：
  * 若 tx.account_id in S 或 tx.counterparty_id in S（即本次交易两端直接命中制裁名单），则传染跳数 hop = 1；
  * 否则计算 tx.account_id 与 tx.counterparty_id 到集合 S 中任意实体的最短无向边路径长度 d_min：
    传染跳数 hop = d_min + 1（例如 tx.counterparty_id 曾与受制裁实体直接交易过，即 d_min = 1，则本次交易 hop = 2；
    若隔一层中间跳板账户，d_min = 2，则本次交易 hop = 3）；
  * 若 hop > 3 或不可达，记为 0（无三跳内制裁传染）。
"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import open_connection


_CHUNK = 400


def load_sanctioned(conn, tenant_id: str) -> set[str]:
    return {
        r["entity_id"]
        for r in conn.execute(
            "SELECT entity_id FROM sanctioned_entities WHERE tenant_id = ? AND active = 1", (tenant_id,)
        )
    }


def _neighbors(conn, tenant_id: str, nodes: list[str], win_start: int, ts: int) -> set[str]:
    """窗口内与 nodes 任一节点直接相连的全部节点（索引范围查询，分块 IN）。"""
    out: set[str] = set()
    for i in range(0, len(nodes), _CHUNK):
        part = nodes[i : i + _CHUNK]
        ph = ",".join("?" for _ in part)
        args = (tenant_id, win_start, ts, *part)
        for r in conn.execute(
            "SELECT counterparty_id AS n FROM transactions WHERE tenant_id = ? AND ts >= ? AND ts <= ? "
            f"AND account_id IN ({ph})",
            args,
        ):
            out.add(r["n"])
        for r in conn.execute(
            "SELECT account_id AS n FROM transactions WHERE tenant_id = ? AND ts >= ? AND ts <= ? "
            f"AND counterparty_id IN ({ph})",
            args,
        ):
            out.add(r["n"])
    return out


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    conn=None,
    sanctioned: set[str] | None = None,
) -> int:
    """从当前交易两端点出发在 [ts-86400, ts] 窗口图上做至多 2 层索引化 BFS（反向搜索受制裁实体）。

    当前交易自身的边仅连接两端点（均为起点），不会缩短任何最短路，故无需入图。
    hop = d_min + 1（d_min ∈ {1,2}），不可达或 hop>3 返回 0。
    """
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        if sanctioned is None:
            sanctioned = load_sanctioned(conn, tenant_id)
        if not sanctioned:
            return 0
        if account_id in sanctioned or counterparty_id in sanctioned:
            return 1
        win_start = ts - SLIDING_WINDOW_SECONDS
        starts = list({account_id, counterparty_id})
        level1 = _neighbors(conn, tenant_id, starts, win_start, ts)
        if level1 & sanctioned:
            return 2
        frontier = [n for n in level1 if n not in starts]
        if not frontier:
            return 0
        level2 = _neighbors(conn, tenant_id, frontier, win_start, ts)
        if level2 & sanctioned:
            return 3
        return 0
    finally:
        if own:
            conn.close()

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
    conn = open_connection(db_path)
    try:
        conn.execute(
            "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
            "active = excluded.active, updated_at = excluded.updated_at",
            (caller.tenant_id, ent, str(list_source or "CUSTOM"), act_val, now_ts),
        )
    finally:
        conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": list_source,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
