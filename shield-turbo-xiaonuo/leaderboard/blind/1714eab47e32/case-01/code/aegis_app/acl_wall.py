# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎（独立 acl_epoch 缓存，与文档索引彻底解耦）。"""
from __future__ import annotations

import time
from typing import Any

from .db import get_db_connection
from .delegation import get_perm_snapshot
from .runtime import get_tenant_runtime


class AclSnapshot:
    """租户文档隔离墙规则快照：doc_id -> (user_allow, user_deny, org_effects_by_node)。"""

    __slots__ = ("epoch", "by_doc")

    def __init__(
        self,
        epoch: int,
        by_doc: dict[str, tuple[frozenset[str], frozenset[str], dict[str, frozenset[str]]]],
    ) -> None:
        self.epoch = epoch
        self.by_doc = by_doc


def get_acl_snapshot(db_path: str, tenant_id: str) -> AclSnapshot:
    rt = get_tenant_runtime(db_path, tenant_id)
    snap: AclSnapshot | None = rt.acl_cache
    if snap is not None and snap.epoch == rt.acl_epoch:
        return snap

    with rt.meta_lock:
        snap = rt.acl_cache
        if snap is not None and snap.epoch == rt.acl_epoch:
            return snap

        epoch = rt.acl_epoch
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
                "WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()

        temp: dict[str, tuple[set[str], set[str], dict[str, set[str]]]] = {}
        for r in rows:
            did = str(r["doc_id"])
            stype = str(r["subject_type"])
            sid = str(r["subject_id"])
            eff = str(r["effect"]).upper()
            entry = temp.get(did)
            if entry is None:
                entry = (set(), set(), {})
                temp[did] = entry
            if stype == "USER":
                if eff == "ALLOW":
                    entry[0].add(sid)
                elif eff == "DENY":
                    entry[1].add(sid)
            elif stype == "ORG_NODE":
                entry[2].setdefault(sid, set()).add(eff)

        by_doc: dict[str, tuple[frozenset[str], frozenset[str], dict[str, frozenset[str]]]] = {
            did: (
                frozenset(u_allow),
                frozenset(u_deny),
                {nid: frozenset(effs) for nid, effs in org_map.items()},
            )
            for did, (u_allow, u_deny, org_map) in temp.items()
        }
        snap = AclSnapshot(epoch=epoch, by_doc=by_doc)
        rt.acl_cache = snap
        return snap


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链。"""
    perm_snap = get_perm_snapshot(db_path, tenant_id)
    cached = perm_snap.org_lineage.get(start_node_id)
    if cached is not None:
        return list(cached)
    return [start_node_id] if start_node_id else []


def is_doc_blocked_fast(
    acl_snap: AclSnapshot,
    user_id: str,
    lineage: tuple[str, ...],
    doc_id: str,
) -> bool:
    """纯内存 O(depth) 三级隔离墙裁决，供检索循环零 I/O 调用。"""
    rule = acl_snap.by_doc.get(doc_id)
    if rule is None:
        return False
    u_allow, u_deny, org_map = rule
    if user_id in u_allow:
        return False
    if user_id in u_deny:
        return True
    if not org_map:
        return False
    for node_id in lineage:
        effs = org_map.get(node_id)
        if effs:
            if "DENY" in effs:
                return True
            if "ALLOW" in effs:
                return False
    return False


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    perm_snap = get_perm_snapshot(db_path, tenant_id)
    u_info = perm_snap.users.get(user_id)
    if u_info is None or u_info[2] != 1:
        return True
    acl_snap = get_acl_snapshot(db_path, tenant_id)
    lineage = perm_snap.org_lineage.get(u_info[0], (u_info[0],))
    return is_doc_blocked_fast(acl_snap, user_id, lineage, doc_id)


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
    """配置或停用文档利益冲突隔离墙规则（仅递增 acl_epoch，绝不触发文档倒排索引重建）。"""
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    now_ts = int(time.time())
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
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
        conn.execute("COMMIT")

    get_tenant_runtime(db_path, tenant_id).bump_acl_epoch()
    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
