# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎。

裁决优先级规则（从高到低）：
1. 个人显式豁免（USER + ALLOW）—— 直接放行；
2. 个人显式封禁（USER + DENY）—— 直接阻断；
3. 组织层级就近原则（ORG_NODE）：沿操作员部门向根逐级上溯，取最近且有规则节点的裁决（同节点 DENY 优先）；
4. 无匹配规则默认放行。

批量裁决：一次读取候选文档的全部规则与组织树，零逐文档查询。
"""
from __future__ import annotations

import time
from typing import Any, Iterable

from .db import open_connection, write_txn

_CHUNK = 400


def load_org_map(conn, tenant_id: str) -> dict[str, tuple[str | None, str | None]]:
    rows = conn.execute(
        "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()
    return {r["node_id"]: (r["parent_node_id"], r["inherited_role"]) for r in rows}


def lineage_from_map(org_map: dict, start_node_id: str | None) -> list[str]:
    lineage: list[str] = []
    curr = start_node_id
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        entry = org_map.get(curr)
        curr = entry[0] if entry else None
    return lineage


def get_org_lineage(db_path: str, tenant_id: str, start_node_id: str) -> list[str]:
    conn = open_connection(db_path)
    try:
        return lineage_from_map(load_org_map(conn, tenant_id), start_node_id)
    finally:
        conn.close()


def blocked_doc_ids(conn, tenant_id: str, user_id: str, doc_ids: Iterable[str]) -> set[str]:
    """返回 doc_ids 中被该操作员的隔离墙封禁的子集。"""
    ids = list(doc_ids)
    u_row = conn.execute(
        "SELECT org_node_id FROM users WHERE tenant_id = ? AND user_id = ? AND active = 1",
        (tenant_id, user_id),
    ).fetchone()
    if not u_row:
        return set(ids)
    if not ids:
        return set()

    rules: dict[str, list[tuple[str, str, str]]] = {}
    for i in range(0, len(ids), _CHUNK):
        part = ids[i : i + _CHUNK]
        ph = ",".join("?" for _ in part)
        for r in conn.execute(
            "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
            f"WHERE tenant_id = ? AND active = 1 AND doc_id IN ({ph})",
            (tenant_id, *part),
        ):
            rules.setdefault(r["doc_id"], []).append(
                (r["subject_type"], r["subject_id"], str(r["effect"]).upper())
            )
    if not rules:
        return set()

    lineage = lineage_from_map(load_org_map(conn, tenant_id), u_row["org_node_id"])
    blocked: set[str] = set()
    for did, rs in rules.items():
        user_effects = {e for t, s, e in rs if t == "USER" and s == user_id}
        if "ALLOW" in user_effects:
            continue
        if "DENY" in user_effects:
            blocked.add(did)
            continue
        by_node: dict[str, set[str]] = {}
        for t, s, e in rs:
            if t == "ORG_NODE":
                by_node.setdefault(s, set()).add(e)
        for node_id in lineage:
            effs = by_node.get(node_id)
            if effs:
                if "DENY" in effs:
                    blocked.add(did)
                break
    return blocked


def is_doc_blocked_by_wall(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    conn = open_connection(db_path)
    try:
        return doc_id in blocked_doc_ids(conn, tenant_id, user_id, [doc_id])
    finally:
        conn.close()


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
    """配置或停用文档利益冲突隔离墙规则（USER / ORG_NODE，DENY / ALLOW）；全参数化写入。"""
    norm_type = str(subject_type or "").upper()
    norm_effect = str(effect or "DENY").upper()
    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")
    subject_id = str(subject_id or "")
    if not subject_id or len(subject_id) > 128 or not doc_id or len(doc_id) > 128:
        raise ValueError("Invalid doc_id or subject_id")

    now_ts = int(time.time())
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            doc_row = conn.execute(
                "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                (tenant_id, doc_id),
            ).fetchone()
            if not doc_row:
                raise LookupError(f"Document not found in tenant: {doc_id}")
            if active:
                dup = conn.execute(
                    "SELECT 1 FROM doc_acl_rules WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? "
                    "AND subject_id = ? AND effect = ? AND active = 1 LIMIT 1",
                    (tenant_id, doc_id, norm_type, subject_id, norm_effect),
                ).fetchone()
                if dup:
                    conn.execute(
                        "UPDATE doc_acl_rules SET updated_at = ? WHERE tenant_id = ? AND doc_id = ? AND subject_type = ? "
                        "AND subject_id = ? AND effect = ? AND active = 1",
                        (now_ts, tenant_id, doc_id, norm_type, subject_id, norm_effect),
                    )
                else:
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
    finally:
        conn.close()

    return {
        "tenant_id": tenant_id,
        "doc_id": doc_id,
        "subject_type": norm_type,
        "subject_id": subject_id,
        "effect": norm_effect,
        "active": bool(active),
    }
