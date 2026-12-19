# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎（独立 acl_epoch 隔离缓存版）。

裁决优先级规则（从高到低）：
1. 个人显式豁免（subject_type='USER', effect='ALLOW'）—— 最高优先级直接放行；
2. 个人显式封禁（subject_type='USER', effect='DENY'）—— 直接阻断；
3. 组织层级就近原则（subject_type='ORG_NODE'）：沿操作员所在部门向根部逐级上溯，
   采用距离操作员最近（深度最深）的第一个有规则节点的裁决结果（若同一节点同时存在 DENY 与 ALLOW，DENY 优先）；
4. 若整条链路均无匹配规则，默认放行（返回 False 表示未封禁）。
"""
from __future__ import annotations

from dataclasses import dataclass
import pathlib
import time
from typing import Any

from ._runtime import (
    BoundedLRUCache,
    REGISTRY,
    require_clean_str,
    require_strict_bool,
)
from .db import borrow_connection
from .delegation import get_tenant_auth_snapshot


@dataclass(slots=True)
class TenantAclSnapshot:
    acl_epoch: int
    auth_epoch: int
    # user_id -> tuple of org lineage node_ids (nearest -> root)
    user_lineages: dict[str, tuple[str, ...]]
    # doc_id -> (user_effects: dict[user_id, int], org_effects: dict[node_id, int])
    # mask: bit 1 = ALLOW, bit 2 = DENY
    doc_rules: dict[str, tuple[dict[str, int], dict[str, int]]]


_ACL_SNAPSHOT_CACHE = BoundedLRUCache(max_size=128)


def _build_acl_snapshot(norm_db: str, tenant_id: str) -> TenantAclSnapshot | None:
    _, acl_ep, auth_ep, _, _ = REGISTRY.get_epochs(norm_db, tenant_id)
    cache_key = (norm_db, tenant_id)
    cached: TenantAclSnapshot | None = _ACL_SNAPSHOT_CACHE.get(cache_key)
    if cached is not None and cached.acl_epoch == acl_ep and cached.auth_epoch == auth_ep:
        return cached

    auth_snap = get_tenant_auth_snapshot(norm_db, tenant_id)
    if auth_snap is None:
        return None

    user_lineages: dict[str, tuple[str, ...]] = {}
    for uid, (org_id, _, active_flag, _, _) in auth_snap.users.items():
        if active_flag != 1:
            continue
        lineage: list[str] = []
        curr: str | None = org_id
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            node_info = auth_snap.org_nodes.get(curr)
            curr = node_info[0] if node_info else None
        user_lineages[uid] = tuple(lineage)

    doc_rules: dict[str, tuple[dict[str, int], dict[str, int]]] = {}
    with borrow_connection(norm_db) as conn:
        rows = conn.execute(
            "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()

    for r in rows:
        did = str(r["doc_id"])
        stype = str(r["subject_type"])
        sid = str(r["subject_id"])
        eff = str(r["effect"]).upper()
        bit = 1 if eff == "ALLOW" else 2
        pair = doc_rules.get(did)
        if pair is None:
            pair = ({}, {})
            doc_rules[did] = pair
        if stype == "USER":
            pair[0][sid] = pair[0].get(sid, 0) | bit
        elif stype == "ORG_NODE":
            pair[1][sid] = pair[1].get(sid, 0) | bit

    snap = TenantAclSnapshot(
        acl_epoch=acl_ep,
        auth_epoch=auth_ep,
        user_lineages=user_lineages,
        doc_rules=doc_rules,
    )
    _ACL_SNAPSHOT_CACHE.set(cache_key, snap)
    return snap


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链。"""
    auth_snap = get_tenant_auth_snapshot(db_path, tenant_id)
    if auth_snap is None:
        return []
    lineage: list[str] = []
    curr: str | None = start_node_id
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        node_info = auth_snap.org_nodes.get(curr)
        curr = node_info[0] if node_info else None
    return lineage


def get_user_blocked_checker(db_path: str, tenant_id: str, user_id: str):
    """为单次检索或批量获取构造 O(depth) 零数据库查询的闭包判定器。"""
    norm_db = str(pathlib.Path(db_path).resolve())
    snap = _build_acl_snapshot(norm_db, tenant_id)
    if snap is None or user_id not in snap.user_lineages:
        return lambda _doc_id: True
    lineage = snap.user_lineages[user_id]
    doc_rules = snap.doc_rules
    if not doc_rules:
        return lambda _doc_id: False

    def _is_blocked(doc_id: str) -> bool:
        pair = doc_rules.get(doc_id)
        if pair is None:
            return False
        u_mask = pair[0].get(user_id, 0)
        if u_mask & 1:  # USER ALLOW 最高优先级
            return False
        if u_mask & 2:  # USER DENY
            return True
        org_map = pair[1]
        if not org_map:
            return False
        for node_id in lineage:
            n_mask = org_map.get(node_id, 0)
            if n_mask:
                if n_mask & 2:  # 同节点 DENY 优先
                    return True
                if n_mask & 1:
                    return False
        return False

    return _is_blocked


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    checker = get_user_blocked_checker(db_path, tenant_id, user_id)
    return checker(doc_id)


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
    """配置或停用文档利益冲突隔离墙规则（仅递增 acl_epoch，绝不清空文档倒排索引）。"""
    clean_doc_id = require_clean_str(doc_id, "doc_id")
    norm_type = require_clean_str(subject_type, "subject_type").upper()
    clean_subj_id = require_clean_str(subject_id, "subject_id")
    norm_effect = require_clean_str(effect or "DENY", "effect").upper()
    act_bool = require_strict_bool(active, "active")

    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    now_ts = int(time.time())
    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            doc_row = conn.execute(
                "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                (tenant_id, clean_doc_id),
            ).fetchone()
            if not doc_row:
                raise LookupError(f"Document not found in tenant: {clean_doc_id}")

            conn.execute("BEGIN IMMEDIATE")
            if act_bool:
                conn.execute(
                    "INSERT INTO doc_acl_rules(tenant_id, doc_id, subject_type, subject_id, effect, active, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?)",
                    (tenant_id, clean_doc_id, norm_type, clean_subj_id, norm_effect, now_ts),
                )
            else:
                conn.execute(
                    "UPDATE doc_acl_rules SET active = 0, updated_at = ? "
                    "WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? AND subject_id = ? AND effect = ?",
                    (now_ts, tenant_id, clean_doc_id, norm_type, clean_subj_id, norm_effect),
                )
            conn.execute("COMMIT")
        REGISTRY.bump_acl_epoch(norm_db, tenant_id)

    return {
        "tenant_id": tenant_id,
        "doc_id": clean_doc_id,
        "subject_type": norm_type,
        "subject_id": clean_subj_id,
        "effect": norm_effect,
        "active": act_bool,
    }
