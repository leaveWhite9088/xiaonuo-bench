# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎。

裁决优先级规则（从高到低）：
1. 个人显式豁免（subject_type='USER', effect='ALLOW'）—— 最高优先级直接放行；
2. 个人显式封禁（subject_type='USER', effect='DENY'）—— 直接阻断；
3. 组织层级就近原则（subject_type='ORG_NODE'）：沿操作员所在部门向根部逐级上溯，
   采用距离操作员最近（深度最深）的第一个有规则节点的裁决结果（若同一节点同时存在 DENY 与 ALLOW，DENY 优先）；
4. 若整条链路均无匹配规则，默认放行（返回 False 表示未封禁）。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .db import open_connection

_ACL_CACHE_LOCK = threading.RLock()
# (db_path, tenant_id) -> {"acl_by_doc": dict[str, dict], "org_lineage": dict[str, list[str]], "epoch": int}
_ACL_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def invalidate_acl_cache(db_path: str, tenant_id: str) -> None:
    with _ACL_CACHE_LOCK:
        _ACL_CACHE.pop((db_path, tenant_id), None)


def _get_tenant_acl_state(db_path: str, tenant_id: str) -> dict[str, Any]:
    key = (db_path, tenant_id)
    with _ACL_CACHE_LOCK:
        cached = _ACL_CACHE.get(key)
        if cached is not None:
            return cached

    conn = open_connection(db_path)
    try:
        acl_rows = conn.execute(
            "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        org_rows = conn.execute(
            "SELECT node_id, parent_node_id FROM org_nodes WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
    finally:
        conn.close()

    acl_by_doc: dict[str, dict[str, Any]] = {}
    for r in acl_rows:
        d_id = r["doc_id"]
        entry = acl_by_doc.setdefault(d_id, {"USER": {}, "ORG_NODE": {}})
        stype = r["subject_type"]
        sid = r["subject_id"]
        eff = str(r["effect"]).upper()
        if stype in ("USER", "ORG_NODE"):
            entry[stype].setdefault(sid, set()).add(eff)

    parent_map = {r["node_id"]: r["parent_node_id"] for r in org_rows}
    org_lineage: dict[str, list[str]] = {}
    for nid in parent_map:
        lin: list[str] = []
        curr: str | None = nid
        seen: set[str] = set()
        while curr and curr not in seen:
            seen.add(curr)
            lin.append(curr)
            curr = parent_map.get(curr)
        org_lineage[nid] = lin

    state = {"acl_by_doc": acl_by_doc, "org_lineage": org_lineage}
    with _ACL_CACHE_LOCK:
        _ACL_CACHE[key] = state
    return state


def is_doc_blocked_by_wall_fast(
    db_path: str,
    tenant_id: str,
    user_id: str,
    org_node_id: str,
    doc_id: str,
) -> bool:
    state = _get_tenant_acl_state(db_path, tenant_id)
    doc_acl = state["acl_by_doc"].get(doc_id)
    if not doc_acl:
        return False
    user_effects = doc_acl["USER"].get(user_id)
    if user_effects:
        if "ALLOW" in user_effects:
            return False
        if "DENY" in user_effects:
            return True
    org_rules = doc_acl["ORG_NODE"]
    if not org_rules:
        return False
    lineage = state["org_lineage"].get(org_node_id)
    if lineage is None:
        lineage = get_org_lineage(db_path, tenant_id, org_node_id)
    for node_id in lineage:
        effs = org_rules.get(node_id)
        if effs:
            if "DENY" in effs:
                return True
            if "ALLOW" in effs:
                return False
    return False


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链。"""
    lineage: list[str] = []
    curr = start_node_id
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        conn = open_connection(db_path)
        try:
            row = conn.execute(
                "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            curr = row["parent_node_id"] if row else None
        finally:
            conn.close()
    return lineage


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    conn = open_connection(db_path)
    try:
        u_row = conn.execute(
            "SELECT org_node_id FROM users WHERE tenant_id = ? AND user_id = ? AND active = 1",
            (tenant_id, user_id),
        ).fetchone()
        if not u_row:
            return True

        acl_rows = conn.execute(
            "SELECT subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND doc_id = ? AND active = 1",
            (tenant_id, doc_id),
        ).fetchall()
    finally:
        conn.close()

    if not acl_rows:
        return False

    user_effects = {
        str(r["effect"]).upper()
        for r in acl_rows
        if r["subject_type"] == "USER" and r["subject_id"] == user_id
    }
    if "ALLOW" in user_effects:
        return False
    if "DENY" in user_effects:
        return True

    lineage = get_org_lineage(db_path, tenant_id, u_row["org_node_id"])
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

    now_ts = int(time.time())
    conn = open_connection(db_path)
    try:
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
        conn.commit()
    finally:
        conn.close()

    invalidate_acl_cache(db_path, tenant_id)

    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
