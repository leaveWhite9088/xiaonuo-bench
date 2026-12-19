# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎。

裁决优先级规则（从高到低）：
1. 个人显式豁免（subject_type='USER', effect='ALLOW'）—— 最高优先级直接放行；
2. 个人显式封禁（subject_type='USER', effect='DENY'）—— 直接阻断；
3. 组织层级就近原则（subject_type='ORG_NODE'）：沿操作员所在部门向根部逐级上溯，
   采用距离操作员最近（深度最深）的第一个有规则节点的裁决结果（若同一节点同时存在 DENY 与 ALLOW，DENY 优先）；
4. 若整条链路均无匹配规则，默认放行（返回 False 表示未封禁）。

性能改造要点：原版 `get_org_lineage` 为**每上溯一层新开一次数据库连接**，
且检索流程对每篇候选文档都独立重查一次 ACL 规则 + 重走一次组织链（N 次 × 多层连接）。
现改为「一次连接内完成组织链解析」，并新增 `resolve_wall_blocked_map` 批量裁决：
整批候选文档共用**一条组织链 + 一次 `doc_acl_rules` IN 查询**，逐文档裁决结果与原版完全一致。
"""
from __future__ import annotations

import time
from typing import Any, Iterable

from .db import db_session, open_connection, write_transaction

_SQL_CHUNK = 400


def _load_org_lineage(conn, tenant_id: str, start_node_id: str) -> list[str]:
    lineage: list[str] = []
    curr = start_node_id
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        row = conn.execute(
            "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
            (tenant_id, curr),
        ).fetchone()
        curr = row["parent_node_id"] if row else None
    return lineage


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链（单连接内完成）。"""
    with db_session(db_path) as conn:
        return _load_org_lineage(conn, tenant_id, start_node_id)


def _resolve_org_node_id(conn, tenant_id: str, user_id: str) -> str | None:
    row = conn.execute(
        "SELECT org_node_id FROM users WHERE tenant_id = ? AND user_id = ? AND active = 1",
        (tenant_id, user_id),
    ).fetchone()
    return row["org_node_id"] if row else None


def _decide_from_acl_rows(
    acl_rows: Iterable[Any],
    user_id: str,
    lineage: list[str],
) -> bool:
    user_effects = {
        str(r["effect"]).upper()
        for r in acl_rows
        if r["subject_type"] == "USER" and r["subject_id"] == user_id
    }
    if "ALLOW" in user_effects:
        return False
    if "DENY" in user_effects:
        return True

    org_effects_by_node: dict[str, set[str]] = {}
    for r in acl_rows:
        if r["subject_type"] == "ORG_NODE":
            org_effects_by_node.setdefault(r["subject_id"], set()).add(str(r["effect"]).upper())

    for node_id in lineage:
        effs = org_effects_by_node.get(node_id)
        if effs:
            if "DENY" in effs:
                return True
            if "ALLOW" in effs:
                return False
    return False


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    with db_session(db_path) as conn:
        org_node_id = _resolve_org_node_id(conn, tenant_id, user_id)
        if org_node_id is None:
            return True
        acl_rows = conn.execute(
            "SELECT subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND doc_id = ? AND active = 1",
            (tenant_id, doc_id),
        ).fetchall()
        if not acl_rows:
            return False
        lineage = _load_org_lineage(conn, tenant_id, org_node_id)
    return _decide_from_acl_rows(acl_rows, user_id, lineage)


def resolve_wall_blocked_map(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_ids: list[str],
    *,
    conn=None,
) -> dict[str, bool]:
    """批量裁决：返回 {doc_id: 是否被封禁}。一次组织链解析 + 一次 ACL IN 查询。"""
    if not doc_ids:
        return {}
    owns = conn is None
    if owns:
        conn = open_connection(db_path)
    try:
        org_node_id = _resolve_org_node_id(conn, tenant_id, user_id)
        if org_node_id is None:
            return {d: True for d in doc_ids}
        lineage = _load_org_lineage(conn, tenant_id, org_node_id)
        rows_by_doc: dict[str, list[Any]] = {}
        unique_ids = list(dict.fromkeys(doc_ids))
        for start in range(0, len(unique_ids), _SQL_CHUNK):
            chunk = unique_ids[start: start + _SQL_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
                f"WHERE tenant_id = ? AND active = 1 AND doc_id IN ({placeholders})",
                (tenant_id, *chunk),
            ).fetchall()
            for r in rows:
                rows_by_doc.setdefault(r["doc_id"], []).append(r)
    finally:
        if owns:
            conn.close()

    blocked: dict[str, bool] = {}
    for doc_id in doc_ids:
        acl_rows = rows_by_doc.get(doc_id)
        if not acl_rows:
            blocked[doc_id] = False
            continue
        blocked[doc_id] = _decide_from_acl_rows(acl_rows, user_id, lineage)
    return blocked


def upsert_doc_acl_rule(
    db_path: str,
    tenant_id: str,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
) -> dict[str, Any]:
    """配置或停用文档利益冲突隔离墙规则（支持 USER / ORG_NODE 与 DENY / ALLOW）。"""
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")
    if not doc_id:
        raise ValueError("doc_id is required")
    if not subject_id or len(str(subject_id)) > 256:
        raise ValueError("subject_id is required and bounded")

    now_ts = int(time.time())
    with write_transaction(db_path) as conn:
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

    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
