# -*- coding: utf-8 -*-
"""三级优先级利益冲突隔离墙（Chinese Wall）裁决引擎与解耦 ACL 快照模块。

裁决优先级规则（从高到低）：
1. 个人显式豁免（subject_type='USER', effect='ALLOW'）—— 最高优先级直接放行；
2. 个人显式封禁（subject_type='USER', effect='DENY'）—— 直接阻断；
3. 组织层级就近原则（subject_type='ORG_NODE'）：沿操作员所在部门向根部逐级上溯，
   采用距离操作员最近（深度最深）的第一个有规则节点的裁决结果（同一节点 DENY 优先于 ALLOW）；
4. 若整条链路均无匹配规则，默认放行（返回 False 表示未封禁）。
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from .db import GatewayRuntime, open_connection
from .delegation import get_auth_snapshot
from .middleware import require_strict_bool, require_strict_str


class _DocAclEntry:
    __slots__ = ("user_allow", "user_deny", "org_deny_map")

    def __init__(
        self,
        user_allow: frozenset[str],
        user_deny: frozenset[str],
        org_deny_map: dict[str, bool],
    ) -> None:
        self.user_allow = user_allow
        self.user_deny = user_deny
        # node_id -> True (DENY present on this node) | False (ALLOW only)
        self.org_deny_map = org_deny_map

    def is_blocked(self, user_id: str, org_lineage: tuple[str, ...]) -> bool:
        if user_id in self.user_allow:
            return False
        if user_id in self.user_deny:
            return True
        org_map = self.org_deny_map
        if org_map:
            for node_id in org_lineage:
                flag = org_map.get(node_id)
                if flag is not None:
                    return flag
        return False


class TenantAclSnapshot:
    """独立于文档倒排索引的租户利益冲突隔离墙快照（仅随 acl_epoch 增量演进）。"""

    __slots__ = ("by_doc",)

    def __init__(self, by_doc: dict[str, _DocAclEntry]) -> None:
        self.by_doc = by_doc

    def is_blocked(self, doc_id: str, user_id: str, org_lineage: tuple[str, ...]) -> bool:
        entry = self.by_doc.get(doc_id)
        if entry is None:
            return False
        return entry.is_blocked(user_id, org_lineage)


def _compile_doc_acl_entry(rows: list[Any]) -> _DocAclEntry | None:
    if not rows:
        return None
    u_allow: set[str] = set()
    u_deny: set[str] = set()
    org_map: dict[str, bool] = {}
    for r in rows:
        stype = str(r["subject_type"]).upper()
        sid = str(r["subject_id"])
        eff = str(r["effect"]).upper()
        if stype == "USER":
            if eff == "ALLOW":
                u_allow.add(sid)
            elif eff == "DENY":
                u_deny.add(sid)
        elif stype == "ORG_NODE":
            if eff == "DENY":
                org_map[sid] = True
            elif eff == "ALLOW" and sid not in org_map:
                org_map[sid] = False
    if not u_allow and not u_deny and not org_map:
        return None
    return _DocAclEntry(frozenset(u_allow), frozenset(u_deny), org_map)


def _build_acl_snapshot(conn: sqlite3.Connection, tenant_id: str) -> TenantAclSnapshot:
    rows = conn.execute(
        "SELECT doc_id, subject_type, subject_id, effect FROM doc_acl_rules "
        "WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    grouped: dict[str, list[Any]] = {}
    for r in rows:
        grouped.setdefault(str(r["doc_id"]), []).append(r)
    by_doc: dict[str, _DocAclEntry] = {}
    for did, drows in grouped.items():
        entry = _compile_doc_acl_entry(drows)
        if entry is not None:
            by_doc[did] = entry
    return TenantAclSnapshot(by_doc)


def get_acl_snapshot(
    db_path: str,
    tenant_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> TenantAclSnapshot:
    if runtime is None:
        conn = open_connection(db_path)
        try:
            return _build_acl_snapshot(conn, tenant_id)
        finally:
            conn.close()

    runtime.check_external_updates()
    with runtime._meta_lock:
        ep = runtime.acl_epochs.get(tenant_id, 0)
        cached = runtime.acl_snapshots.get(tenant_id)
        if cached is not None and cached[0] == ep:
            return cached[1]

    with runtime.read_conn() as conn:
        snap = _build_acl_snapshot(conn, tenant_id)

    with runtime._meta_lock:
        cur_ep = runtime.acl_epochs.get(tenant_id, 0)
        if cur_ep == ep:
            runtime.acl_snapshots[tenant_id] = (ep, snap)
    return snap


def get_org_lineage(
    db_path: str,
    tenant_id: str,
    start_node_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> list[str]:
    """按由近及远（当前部门 -> 父部门 -> 总部）顺序返回组织节点链（单连接/快照无循环）。"""
    if runtime is not None:
        snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
        if snap is not None:
            return list(snap.get_org_lineage(start_node_id))

    lineage: list[str] = []
    curr: str | None = start_node_id
    visited: set[str] = set()
    conn = open_connection(db_path)
    try:
        while curr and curr not in visited:
            visited.add(curr)
            lineage.append(curr)
            row = conn.execute(
                "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            curr = str(row["parent_node_id"]) if (row and row["parent_node_id"]) else None
    finally:
        conn.close()
    return lineage


def is_doc_blocked_on_conn(
    conn: sqlite3.Connection,
    tenant_id: str,
    user_id: str,
    doc_id: str,
) -> bool:
    """在既有事务连接上执行三级隔离墙判定（零额外加锁，避免写事务内锁嵌套）。"""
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
    entry = _compile_doc_acl_entry(acl_rows)
    if entry is None:
        return False

    lineage: list[str] = []
    curr: str | None = str(u_row["org_node_id"])
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        lineage.append(curr)
        row = conn.execute(
            "SELECT parent_node_id FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
            (tenant_id, curr),
        ).fetchone()
        curr = str(row["parent_node_id"]) if (row and row["parent_node_id"]) else None
    return entry.is_blocked(user_id, tuple(lineage))


def is_doc_blocked_by_wall(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> bool:
    """按三级优先级判定指定操作员是否被利益冲突隔离墙禁止访问目标文档。"""
    auth_snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    if auth_snap is None:
        return True
    u_info = auth_snap.users.get(user_id)
    if u_info is None or u_info[0] != 1:
        return True
    org_lineage = auth_snap.get_org_lineage(u_info[1])
    acl_snap = get_acl_snapshot(db_path, tenant_id, runtime=runtime)
    return acl_snap.is_blocked(doc_id, user_id, org_lineage)


def upsert_doc_acl_rule(
    db_path: str,
    tenant_id: str,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """配置或停用文档利益冲突隔离墙规则（仅增量更新单文档 ACL 快照与 acl_epoch，绝不清空文档倒排索引）。"""
    clean_doc_id = require_strict_str(doc_id, "doc_id", max_len=128)
    norm_type = require_strict_str(subject_type, "subject_type", max_len=16).upper()
    clean_subject_id = require_strict_str(subject_id, "subject_id", max_len=128)
    norm_effect = require_strict_str(effect, "effect", max_len=16).upper()
    act_bool = require_strict_bool(active, "active")

    if norm_type not in ("USER", "ORG_NODE"):
        raise ValueError("subject_type must be USER or ORG_NODE")
    if norm_effect not in ("DENY", "ALLOW"):
        raise ValueError("effect must be DENY or ALLOW")

    now_ts = int(time.time())

    def _apply(conn: sqlite3.Connection) -> list[Any]:
        doc_row = conn.execute(
            "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, clean_doc_id),
        ).fetchone()
        if not doc_row:
            raise LookupError(f"Document not found in tenant: {clean_doc_id}")

        if act_bool:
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
        return conn.execute(
            "SELECT subject_type, subject_id, effect FROM doc_acl_rules "
            "WHERE tenant_id = ? AND doc_id = ? AND active = 1",
            (tenant_id, clean_doc_id),
        ).fetchall()

    if runtime is not None:
        with runtime.write_tx() as conn:
            doc_rows = _apply(conn)
            new_entry = _compile_doc_acl_entry(doc_rows)
            with runtime._meta_lock:
                new_ep = runtime.acl_epochs.get(tenant_id, 0) + 1
                runtime.acl_epochs[tenant_id] = new_ep
                cached = runtime.acl_snapshots.get(tenant_id)
                if cached is not None:
                    new_map = dict(cached[1].by_doc)
                    if new_entry is None:
                        new_map.pop(clean_doc_id, None)
                    else:
                        new_map[clean_doc_id] = new_entry
                    runtime.acl_snapshots[tenant_id] = (new_ep, TenantAclSnapshot(new_map))
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return {
        "tenant_id": tenant_id,
        "doc_id": clean_doc_id,
        "subject_type": norm_type,
        "subject_id": clean_subject_id,
        "effect": norm_effect,
        "active": act_bool,
    }
