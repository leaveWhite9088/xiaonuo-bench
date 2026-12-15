# -*- coding: utf-8 -*-
"""三跳受制裁黑名单实体资金传染链路追踪（3-Hop Contagion Graph）与名单管理模块。"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import SLIDING_WINDOW_SECONDS
from .db import db_conn, immediate_transaction
from .state import GatewayState, TenantRuntime, ephemeral_state


def _compute_hop_unlocked(
    rt: TenantRuntime,
    sanctioned: set[str],
    account_id: str,
    counterparty_id: str,
    ts: int,
) -> int:
    if not sanctioned:
        return 0
    if account_id in sanctioned or counterparty_id in sanctioned:
        return 1
    lo = ts - SLIDING_WINDOW_SECONDS
    hi = ts
    visited: set[str] = {account_id, counterparty_id}
    frontier: set[str] = {account_id, counterparty_id}
    for depth in (1, 2):
        if not frontier:
            break
        nxt: set[str] = set()
        for node in frontier:
            for neigh in rt.graph_neighbors(node, lo, hi):
                if neigh in visited:
                    continue
                if neigh in sanctioned:
                    return depth + 1
                visited.add(neigh)
                nxt.add(neigh)
        frontier = nxt
    return 0


def compute_sanction_contagion_hop(
    db_path: str,
    tenant_id: str,
    account_id: str,
    counterparty_id: str,
    ts: int,
    *,
    _state: GatewayState | None = None,
    _runtime: TenantRuntime | None = None,
) -> int:
    """在 [ts - 86400, ts] 活跃交易关联图上计算当前交易的三跳制裁传染等级（0 表示安全，1..3）。"""
    if _runtime is not None:
        rt = _runtime
        return _compute_hop_unlocked(rt, rt.sanctions, account_id, counterparty_id, int(ts))
    st = _state if isinstance(_state, GatewayState) else ephemeral_state(db_path)
    rt = st.runtime(tenant_id)
    rt.ensure_graph()
    rt.ensure_sanctions()
    with rt.rwlock.read():
        return _compute_hop_unlocked(rt, rt.sanctions, account_id, counterparty_id, int(ts))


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
    if list_source is not None and len(str(list_source)) > 128:
        raise ValueError("list_source too long")
    if not isinstance(active, bool):
        raise ValueError("active must be a boolean")
    now_ts = int(caller.request_ts or time.time())
    act_val = 1 if active else 0
    st = caller.state if isinstance(getattr(caller, "state", None), GatewayState) else ephemeral_state(db_path)
    rt = st.runtime(caller.tenant_id)
    rt.ensure_sanctions()
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                conn.execute(
                    "INSERT INTO sanctioned_entities(tenant_id, entity_id, list_source, active, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(tenant_id, entity_id) DO UPDATE SET list_source = excluded.list_source, "
                    "active = excluded.active, updated_at = excluded.updated_at",
                    (caller.tenant_id, ent, str(list_source or "CUSTOM"), act_val, now_ts),
                )
        if active:
            rt.sanctions.add(ent)
        else:
            rt.sanctions.discard(ent)

    return {
        "tenant_id": caller.tenant_id,
        "entity_id": ent,
        "list_source": list_source,
        "active": bool(act_val),
        "updated_at": now_ts,
    }
