# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎（按文档粒度解耦缓存）。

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

from .db import TenantRuntime, get_runtime, pooled_connection, write_transaction
from .middleware import parse_strict_bool, validate_safe_id


class _TenantACLState:
    """单租户 ACL 内存快照（独立于文档倒排索引与 doc_epoch）。"""

    __slots__ = ("org_parents", "lineage_cache", "rules_by_doc")

    def __init__(
        self,
        org_parents: dict[str, str | None],
        rules_by_doc: dict[str, tuple[dict[str, set[str]], dict[str, set[str]]]],
    ) -> None:
        self.org_parents = org_parents
        self.lineage_cache: dict[str, tuple[str, ...]] = {}
        self.rules_by_doc = rules_by_doc

    def get_lineage(self, start_node_id: str) -> tuple[str, ...]:
        cached = self.lineage_cache.get(start_node_id)
        if cached is not None:
            return cached
        lineage: list[str] = []
        curr: str | None = start_node_id
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            curr = self.org_parents.get(curr)
        tup = tuple(lineage)
        if len(self.lineage_cache) < 4096:
            self.lineage_cache[start_node_id] = tup
        return tup

    def is_blocked(self, user_id: str, org_lineage: tuple[str, ...], doc_id: str) -> bool:
        entry = self.rules_by_doc.get(doc_id)
        if entry is None:
            return False
        user_effects_map, org_effects_map = entry
        user_effs = user_effects_map.get(user_id)
        if user_effs:
            if "ALLOW" in user_effs:
                return False
            if "DENY" in user_effs:
                return True
        if org_effects_map:
            for node_id in org_lineage:
                effs = org_effects_map.get(node_id)
                if effs:
                    if "DENY" in effs:
                        return True
                    if "ALLOW" in effs:
                        return False
        return False


def _ensure_acl_state(db_path: str, tenant_rt: TenantRuntime) -> _TenantACLState:
    state: _TenantACLState | None = tenant_rt.acl_state
    if state is not None:
        return state
    with tenant_rt.acl_lock:
        state = tenant_rt.acl_state
        if state is not None:
            return state
        with pooled_connection(db_path) as conn:
            node_rows = conn.execute(
                "SELECT node_id, parent_node_id FROM org_nodes WHERE tenant_id = ?",
                (tenant_rt.tenant_id,),
            ).fetchall()
            acl_rows = conn.execute(
                "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
                "WHERE tenant_id = ? AND active = 1",
                (tenant_rt.tenant_id,),
            ).fetchall()

        org_parents = {
            str(r["node_id"]): (str(r["parent_node_id"]) if r["parent_node_id"] else None)
            for r in node_rows
        }
        rules_by_doc: dict[str, tuple[dict[str, set[str]], dict[str, set[str]]]] = {}
        for r in acl_rows:
            did = str(r["doc_id"])
            stype = str(r["subject_type"]).upper()
            sid = str(r["subject_id"])
            eff = str(r["effect"]).upper()
            bucket = rules_by_doc.get(did)
            if bucket is None:
                bucket = ({}, {})
                rules_by_doc[did] = bucket
            if stype == "USER":
                bucket[0].setdefault(sid, set()).add(eff)
            elif stype == "ORG_NODE":
                bucket[1].setdefault(sid, set()).add(eff)

        state = _TenantACLState(org_parents, rules_by_doc)
        tenant_rt.acl_state = state
        return state


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_acl_state(db_path, tenant_rt)
    with tenant_rt.acl_lock:
        return list(state.get_lineage(start_node_id))


def get_acl_snapshot(db_path: str, tenant_id: str) -> _TenantACLState:
    """获取单租户 ACL 内存快照（供检索热路径批量零 DB 判定）。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    return _ensure_acl_state(db_path, tenant_rt)


def is_doc_blocked_by_wall_cached(
    acl_state: _TenantACLState,
    user_id: str,
    org_lineage: tuple[str, ...],
    doc_id: str,
) -> bool:
    """纯内存 O(depth) 利益冲突隔离墙裁决。"""
    return acl_state.is_blocked(user_id, org_lineage, doc_id)


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_acl_state(db_path, tenant_rt)
    with pooled_connection(db_path) as conn:
        u_row = conn.execute(
            "SELECT org_node_id FROM users WHERE tenant_id = ? AND user_id = ? AND active = 1",
            (tenant_id, user_id),
        ).fetchone()
    if not u_row:
        return True
    with tenant_rt.acl_lock:
        lineage = state.get_lineage(str(u_row["org_node_id"]))
        return state.is_blocked(user_id, lineage, doc_id)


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
    """配置或停用文档利益冲突隔离墙规则，仅增量更新单篇文档 ACL 并递增 acl_epoch。"""
    clean_doc_id = validate_safe_id(doc_id, field="doc_id")
    clean_subject_id = validate_safe_id(subject_id, field="subject_id")
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    active_bool = parse_strict_bool(active, field="active", default=True)
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    now_ts = int(time.time())
    rt = get_runtime(db_path)
    tenant_rt = rt.tenant(tenant_id)

    with write_transaction(db_path) as conn:
        doc_row = conn.execute(
            "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, clean_doc_id),
        ).fetchone()
        if not doc_row:
            raise LookupError(f"Document not found in tenant: {clean_doc_id}")

        if active_bool:
            conn.execute(
                "INSERT INTO doc_acl_rules(tenant_id, doc_id, subject_type, subject_id, effect, active, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, clean_doc_id, norm_type, clean_subject_id, norm_effect, now_ts),
            )
        else:
            conn.execute(
                "UPDATE doc_acl_rules SET active = 0, updated_at = ? "
                "WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? AND subject_id = ? AND effect = ?",
                (now_ts, tenant_id, clean_doc_id, norm_type, clean_subject_id, norm_effect),
            )

        updated_rows = conn.execute(
            "SELECT subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND doc_id = ? AND active = 1",
            (tenant_id, clean_doc_id),
        ).fetchall()

    # 仅刷新单篇 ACL 缓存并递增 acl_epoch，绝不清空文档倒排索引或递增 doc_epoch
    with tenant_rt.acl_lock:
        state: _TenantACLState | None = tenant_rt.acl_state
        if state is not None:
            if not updated_rows:
                state.rules_by_doc.pop(clean_doc_id, None)
            else:
                u_map: dict[str, set[str]] = {}
                o_map: dict[str, set[str]] = {}
                for r in updated_rows:
                    st = str(r["subject_type"]).upper()
                    si = str(r["subject_id"])
                    ef = str(r["effect"]).upper()
                    if st == "USER":
                        u_map.setdefault(si, set()).add(ef)
                    elif st == "ORG_NODE":
                        o_map.setdefault(si, set()).add(ef)
                state.rules_by_doc[clean_doc_id] = (u_map, o_map)
        tenant_rt.acl_epoch += 1

    return {
        "tenant_id": tenant_id,
        "doc_id": clean_doc_id,
        "subject_type": norm_type,
        "subject_id": clean_subject_id,
        "effect": norm_effect,
        "active": active_bool,
    }
