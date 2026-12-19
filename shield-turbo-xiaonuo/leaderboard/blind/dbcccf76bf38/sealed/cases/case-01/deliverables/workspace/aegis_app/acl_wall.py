# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎与解耦增量 ACL 缓存。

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

from .delegation import get_auth_snapshot
from .middleware import parse_strict_bool, parse_strict_str
from .state import EngineContext, get_engine

_ORG_ALLOW_BIT = 1
_ORG_DENY_BIT = 2


class TenantAclIndex:
    """租户级隔离墙内存索引（由独立 acl_epoch 驱动，与文档倒排索引完全解耦）。"""

    __slots__ = ("walled_docs", "user_allow", "user_deny", "org_rules")

    def __init__(self) -> None:
        self.walled_docs: set[str] = set()
        self.user_allow: dict[str, set[str]] = {}
        self.user_deny: dict[str, set[str]] = {}
        self.org_rules: dict[str, dict[str, int]] = {}

    def apply_rule(
        self,
        doc_id: str,
        subject_type: str,
        subject_id: str,
        effect: str,
        active: bool,
    ) -> None:
        if active:
            self.walled_docs.add(doc_id)
            if subject_type == "USER":
                if effect == "ALLOW":
                    self.user_allow.setdefault(doc_id, set()).add(subject_id)
                else:
                    self.user_deny.setdefault(doc_id, set()).add(subject_id)
            else:
                bit = _ORG_ALLOW_BIT if effect == "ALLOW" else _ORG_DENY_BIT
                doc_orgs = self.org_rules.setdefault(doc_id, {})
                doc_orgs[subject_id] = doc_orgs.get(subject_id, 0) | bit
        else:
            if subject_type == "USER":
                target_map = self.user_allow if effect == "ALLOW" else self.user_deny
                s = target_map.get(doc_id)
                if s is not None:
                    s.discard(subject_id)
                    if not s:
                        del target_map[doc_id]
            else:
                bit = _ORG_ALLOW_BIT if effect == "ALLOW" else _ORG_DENY_BIT
                doc_orgs = self.org_rules.get(doc_id)
                if doc_orgs is not None and subject_id in doc_orgs:
                    new_mask = doc_orgs[subject_id] & ~bit
                    if new_mask:
                        doc_orgs[subject_id] = new_mask
                    else:
                        del doc_orgs[subject_id]
                        if not doc_orgs:
                            del self.org_rules[doc_id]
            if (
                doc_id not in self.user_allow
                and doc_id not in self.user_deny
                and doc_id not in self.org_rules
            ):
                self.walled_docs.discard(doc_id)

    def is_blocked(self, doc_id: str, user_id: str, org_lineage: tuple[str, ...]) -> bool:
        if doc_id not in self.walled_docs:
            return False
        ua = self.user_allow.get(doc_id)
        if ua is not None and user_id in ua:
            return False
        ud = self.user_deny.get(doc_id)
        if ud is not None and user_id in ud:
            return True
        doc_orgs = self.org_rules.get(doc_id)
        if doc_orgs is not None:
            for node_id in org_lineage:
                mask = doc_orgs.get(node_id)
                if mask:
                    if mask & _ORG_DENY_BIT:
                        return True
                    if mask & _ORG_ALLOW_BIT:
                        return False
        return False


def _load_acl_index_from_conn(conn: Any, tenant_id: str) -> TenantAclIndex:
    idx = TenantAclIndex()
    rows = conn.execute(
        "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
        "WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    for r in rows:
        idx.apply_rule(
            str(r["doc_id"]),
            str(r["subject_type"]).upper(),
            str(r["subject_id"]),
            str(r["effect"]).upper(),
            True,
        )
    return idx


def get_acl_index(
    db_path: str,
    tenant_id: str,
    *,
    engine: EngineContext | None = None,
) -> tuple[TenantAclIndex, int]:
    """获取租户级隔离墙内存索引及当前 acl_epoch（惰性加载、零整库文档重建）。"""
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.acl_rwlock.read_lock():
        if tenant.acl_index is not None:
            return tenant.acl_index, tenant.acl_epoch
    with tenant.acl_rwlock.write_lock():
        if tenant.acl_index is None:
            with eng.pool.borrow() as conn:
                tenant.acl_index = _load_acl_index_from_conn(conn, tenant_id)
        return tenant.acl_index, tenant.acl_epoch


def get_org_lineage(
    db_path: str,
    tenant_id: str,
    start_node_id: str,
    *,
    engine: EngineContext | None = None,
) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链。"""
    snap, _ = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is not None:
        lin = snap.org_lineage.get(start_node_id)
        if lin is not None:
            return list(lin)
    return [start_node_id] if start_node_id else []


def is_doc_blocked_by_wall(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    engine: EngineContext | None = None,
) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    snap, _ = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is None:
        return True
    u_info = snap.users.get(user_id)
    if not u_info or u_info[4] != 1:
        return True
    org_lineage = snap.org_lineage.get(u_info[1], (u_info[1],))
    acl_idx, _ = get_acl_index(db_path, tenant_id, engine=engine)
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.acl_rwlock.read_lock():
        return acl_idx.is_blocked(doc_id, user_id, org_lineage)


def upsert_doc_acl_rule(
    db_path: str,
    tenant_id: str,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """配置或停用文档利益冲突隔离墙规则：仅增量更新 acl_index 与 acl_epoch，绝不影响文档倒排索引。"""
    did = parse_strict_str(doc_id, "doc_id", max_len=128)
    sid = parse_strict_str(subject_id, "subject_id", max_len=128)
    norm_type = parse_strict_str(subject_type, "subject_type", max_len=16).upper()
    norm_effect = parse_strict_str(effect, "effect", max_len=16).upper()
    is_active = parse_strict_bool(active, "active")

    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    now_ts = int(time.time())
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)

    with tenant.acl_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                doc_row = conn.execute(
                    "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                    (tenant_id, did),
                ).fetchone()
                if not doc_row:
                    raise LookupError(f"Document not found in tenant: {did}")

                if is_active:
                    conn.execute(
                        "INSERT INTO doc_acl_rules(tenant_id, doc_id, subject_type, subject_id, effect, active, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, 1, ?)",
                        (tenant_id, did, norm_type, sid, norm_effect, now_ts),
                    )
                else:
                    conn.execute(
                        "UPDATE doc_acl_rules SET active = 0, updated_at = ? "
                        "WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? AND subject_id = ? AND effect = ?",
                        (now_ts, tenant_id, did, norm_type, sid, norm_effect),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if tenant.acl_index is not None:
            tenant.acl_index.apply_rule(did, norm_type, sid, norm_effect, is_active)
        tenant.acl_epoch += 1

    return {
        "tenant_id": tenant_id,
        "doc_id": did,
        "subject_type": norm_type,
        "subject_id": sid,
        "effect": norm_effect,
        "active": is_active,
    }
