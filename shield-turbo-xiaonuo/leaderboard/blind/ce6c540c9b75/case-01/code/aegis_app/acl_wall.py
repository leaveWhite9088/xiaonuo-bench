# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎。"""
from __future__ import annotations

import time
from typing import Any

from .db import db_conn, immediate_transaction
from .state import GatewayState, ephemeral_state


def _runtime(db_path: str, tenant_id: str, state: GatewayState | None):
    st = state if isinstance(state, GatewayState) else ephemeral_state(db_path)
    return st.runtime(tenant_id)


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str, *, _state: GatewayState | None = None) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链（防环）。"""
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    with rt.rwlock.read():
        lineage: list[str] = []
        visited: set[str] = set()
        curr = start_node_id
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            node = rt.org_nodes.get(curr)
            if node is None:
                break
            curr = node[0]
        return lineage


def is_doc_blocked_by_wall(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    _state: GatewayState | None = None,
) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    rt.ensure_acl()
    with rt.rwlock.read():
        u_row = rt.users.get(user_id)
        if not u_row or not u_row["active"]:
            return True
        return rt.is_doc_blocked(user_id, doc_id)


def upsert_doc_acl_rule(
    db_path: str,
    tenant_id: str,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
    _state: GatewayState | None = None,
) -> dict[str, Any]:
    """配置或停用文档利益冲突隔离墙规则（支持 USER / ORG_NODE 与 DENY / ALLOW）。"""
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_acl()
    now_ts = int(time.time())
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                doc_row = conn.execute(
                    "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                    (tenant_id, doc_id),
                ).fetchone()
                if not doc_row:
                    raise LookupError(f"Document not found in tenant: {doc_id}")
                if active:
                    conn.execute(
                        "INSERT INTO doc_acl_rules(tenant_id, doc_id, subject_type, subject_id, effect, active, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, 1, ?)",
                        (tenant_id, doc_id, norm_type, subject_id, norm_effect, now_ts),
                    )
                else:
                    conn.execute(
                        "UPDATE doc_acl_rules SET active = 0, updated_at = ? "
                        "WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? AND subject_id = ? AND effect = ?",
                        (now_ts, tenant_id, doc_id, norm_type, subject_id, norm_effect),
                    )
        rt.cache_acl_upsert(doc_id, norm_type, subject_id, norm_effect, active)

    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
