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
from typing import Any, Callable

from .db import open_connection
from .validators import parse_strict_bool, parse_strict_str


def get_org_lineage(
    db_path: str,
    tenant_id: str,
    start_node_id: str,
    *,
    runtime: Any | None = None,
) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链（防环路）。"""
    if runtime is not None:
        return list(runtime.get_perm_state(tenant_id).get_org_lineage(start_node_id))

    lineage: list[str] = []
    curr: str | None = start_node_id
    visited: set[str] = set()
    conn = open_connection(db_path, read_only=True)
    try:
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            row = conn.execute(
                "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            curr = row["parent_node_id"] if row else None
    finally:
        conn.close()
    return lineage


def is_doc_blocked_by_wall(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    runtime: Any | None = None,
    org_lineage: tuple[str, ...] | None = None,
) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    if runtime is not None:
        perm = runtime.get_perm_state(tenant_id)
        org_id = perm.active_users_org.get(user_id)
        if org_id is None:
            return True
        lineage = org_lineage if org_lineage is not None else perm.get_org_lineage(org_id)
        return runtime.get_acl_state(tenant_id).is_blocked(user_id, lineage, doc_id)

    conn = open_connection(db_path, read_only=True)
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

        org_effects_by_node: dict[str, set[str]] = {}
        for r in acl_rows:
            if r["subject_type"] == "ORG_NODE":
                org_effects_by_node.setdefault(r["subject_id"], set()).add(str(r["effect"]).upper())

        curr: str | None = u_row["org_node_id"]
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            effs = org_effects_by_node.get(curr)
            if effs:
                if "DENY" in effs:
                    return True
                if "ALLOW" in effs:
                    return False
            row = conn.execute(
                "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            curr = row["parent_node_id"] if row else None
    finally:
        conn.close()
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
    now_ts: int | None = None,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """配置或停用文档利益冲突隔离墙规则（仅更新 acl_epoch，绝不清空文档倒排索引）。"""
    clean_doc_id = parse_strict_str(doc_id, "doc_id", max_len=128)
    clean_subject_id = parse_strict_str(subject_id, "subject_id", max_len=128)
    norm_type = parse_strict_str(subject_type, "subject_type", max_len=16).upper()
    norm_effect = parse_strict_str(effect, "effect", default="DENY", max_len=16).upper()
    clean_active = parse_strict_bool(active, "active", default=True)
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    ts_val = int(now_ts if now_ts is not None else time.time())

    def _apply(conn: Any) -> None:
        doc_row = conn.execute(
            "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, clean_doc_id),
        ).fetchone()
        if not doc_row:
            raise LookupError("Document not found in tenant")
        if clean_active:
            conn.execute(
                "INSERT INTO doc_acl_rules(tenant_id, doc_id, subject_type, subject_id, effect, active, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, clean_doc_id, norm_type, clean_subject_id, norm_effect, ts_val),
            )
        else:
            conn.execute(
                "UPDATE doc_acl_rules SET active = 0, updated_at = ? "
                "WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? AND subject_id = ? AND effect = ?",
                (ts_val, tenant_id, clean_doc_id, norm_type, clean_subject_id, norm_effect),
            )

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [
            lambda: runtime.apply_acl_rule_update(
                tenant_id,
                clean_doc_id,
                norm_type,
                clean_subject_id,
                norm_effect,
                active=clean_active,
            )
        ]
        with runtime.write_transaction(on_commit=callbacks) as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            _apply(conn)
            conn.commit()
        finally:
            conn.close()

    return {
        "tenant_id": tenant_id,
        "doc_id": clean_doc_id,
        "subject_type": norm_type,
        "subject_id": clean_subject_id,
        "effect": norm_effect,
        "active": clean_active,
    }
