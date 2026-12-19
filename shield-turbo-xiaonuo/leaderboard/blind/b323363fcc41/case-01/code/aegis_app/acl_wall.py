# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎（独立 acl_epoch 缓存）。

裁决优先级规则（从高到低）：
1. 个人显式豁免（subject_type='USER', effect='ALLOW'）—— 最高优先级直接放行；
2. 个人显式封禁（subject_type='USER', effect='DENY'）—— 直接阻断；
3. 组织层级就近原则（subject_type='ORG_NODE'）：沿操作员所在部门向根部逐级上溯，
   采用距离操作员最近（深度最深）的第一个有规则节点的裁决结果（若同一节点同时存在 DENY 与 ALLOW，DENY 优先）；
4. 若整条链路均无匹配规则，默认放行（返回 False 表示未封禁）。
"""
from __future__ import annotations

import time
from typing import Any

from .db import borrow_connection
from .state import get_tenant_state


class _TenantAclCache:
    __slots__ = ("acl_epoch", "by_doc", "auth_epoch", "org_parents", "user_org", "lineage_cache")

    def __init__(self, acl_epoch: int, auth_epoch: int) -> None:
        self.acl_epoch = acl_epoch
        self.auth_epoch = auth_epoch
        # doc_id -> (user_allow, user_deny, org_effects: dict[node_id, frozenset[str]])
        self.by_doc: dict[str, tuple[frozenset[str], frozenset[str], dict[str, int]]] = {}
        self.org_parents: dict[str, str | None] = {}
        self.user_org: dict[str, str | None] = {}
        self.lineage_cache: dict[str, tuple[str, ...]] = {}


def _load_org_and_users(db_path: str, tenant_id: str, cache: _TenantAclCache) -> None:
    with borrow_connection(db_path) as conn:
        org_rows = conn.execute(
            "SELECT node_id, parent_node_id FROM org_nodes WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        user_rows = conn.execute(
            "SELECT user_id, org_node_id, active FROM users WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
    cache.org_parents = {r["node_id"]: r["parent_node_id"] for r in org_rows}
    cache.user_org = {
        r["user_id"]: (r["org_node_id"] if int(r["active"]) == 1 else None)
        for r in user_rows
    }
    cache.lineage_cache = {}


def _get_acl_cache(db_path: str, tenant_id: str) -> _TenantAclCache:
    ts = get_tenant_state(db_path, tenant_id)
    with ts.acl_lock:
        cache: _TenantAclCache | None = ts.acl_cache
        if cache is None or cache.acl_epoch != ts.acl_epoch:
            with borrow_connection(db_path) as conn:
                acl_rows = conn.execute(
                    "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
                    "WHERE tenant_id = ? AND active = 1",
                    (tenant_id,),
                ).fetchall()
            grouped: dict[str, tuple[set[str], set[str], dict[str, int]]] = {}
            for r in acl_rows:
                did = r["doc_id"]
                stype = r["subject_type"]
                sid = r["subject_id"]
                eff = str(r["effect"]).upper()
                entry = grouped.get(did)
                if entry is None:
                    entry = (set(), set(), {})
                    grouped[did] = entry
                if stype == "USER":
                    if eff == "ALLOW":
                        entry[0].add(sid)
                    elif eff == "DENY":
                        entry[1].add(sid)
                elif stype == "ORG_NODE":
                    # bitmask: 1=ALLOW, 2=DENY
                    mask = entry[2].get(sid, 0)
                    if eff == "ALLOW":
                        mask |= 1
                    elif eff == "DENY":
                        mask |= 2
                    entry[2][sid] = mask

            new_cache = _TenantAclCache(ts.acl_epoch, ts.auth_epoch)
            new_cache.by_doc = {
                did: (frozenset(ua), frozenset(ud), om)
                for did, (ua, ud, om) in grouped.items()
            }
            if cache is not None and cache.auth_epoch == ts.auth_epoch:
                new_cache.org_parents = cache.org_parents
                new_cache.user_org = cache.user_org
                new_cache.lineage_cache = cache.lineage_cache
            else:
                _load_org_and_users(db_path, tenant_id, new_cache)
            ts.acl_cache = new_cache
            return new_cache

        if cache.auth_epoch != ts.auth_epoch:
            _load_org_and_users(db_path, tenant_id, cache)
            cache.auth_epoch = ts.auth_epoch
        return cache


def _resolve_lineage_cached(cache: _TenantAclCache, start_node_id: str) -> tuple[str, ...]:
    cached = cache.lineage_cache.get(start_node_id)
    if cached is not None:
        return cached
    lineage: list[str] = []
    curr: str | None = start_node_id
    visited: set[str] = set()
    parents = cache.org_parents
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        curr = parents.get(curr)
    res = tuple(lineage)
    cache.lineage_cache[start_node_id] = res
    return res


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链（单次加载缓存，防环路）。"""
    cache = _get_acl_cache(db_path, tenant_id)
    return list(_resolve_lineage_cached(cache, start_node_id))


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    cache = _get_acl_cache(db_path, tenant_id)
    org_node_id = cache.user_org.get(user_id)
    if not org_node_id:
        return True

    rule = cache.by_doc.get(doc_id)
    if rule is None:
        return False

    user_allow, user_deny, org_effects = rule
    if user_id in user_allow:
        return False
    if user_id in user_deny:
        return True
    if not org_effects:
        return False

    for node_id in _resolve_lineage_cached(cache, org_node_id):
        mask = org_effects.get(node_id)
        if mask:
            # DENY(2) 优先于同节点 ALLOW(1)
            if mask & 2:
                return True
            if mask & 1:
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
    """配置或停用文档利益冲突隔离墙规则（仅递增 acl_epoch，绝不触碰文档倒排索引 doc_epoch）。"""
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")
    if not doc_id or not subject_id:
        raise ValueError("doc_id and subject_id are required")

    now_ts = int(time.time())
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        doc_row = conn.execute(
            "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, doc_id),
        ).fetchone()
        if not doc_row:
            conn.execute("ROLLBACK")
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
        conn.execute("COMMIT")

    # 独立递增 acl_epoch，不触碰 doc_epoch / 倒排索引
    ts = get_tenant_state(db_path, tenant_id)
    with ts.acl_lock:
        ts.acl_epoch += 1

    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
