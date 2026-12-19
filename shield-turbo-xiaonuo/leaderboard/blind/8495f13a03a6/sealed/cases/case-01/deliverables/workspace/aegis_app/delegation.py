# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（最多二级转借调）与有效期内级联资格核验模块（迭代、防环路）。"""
from __future__ import annotations

import time
from typing import Any

from .acl_wall import load_org_map
from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import open_connection, write_txn


def _native_roles(conn, tenant_id: str, user_id: str, org_map: dict | None = None) -> set[str]:
    u_row = conn.execute(
        "SELECT org_node_id, base_role, active FROM users WHERE tenant_id = ? AND user_id = ?",
        (tenant_id, user_id),
    ).fetchone()
    if not u_row or not u_row["active"]:
        return set()
    roles: set[str] = {u_row["base_role"]}
    if org_map is None:
        org_map = load_org_map(conn, tenant_id)
    curr = u_row["org_node_id"]
    visited: set[str] = set()
    while curr and curr not in visited and curr in org_map:
        visited.add(curr)
        parent, inh = org_map[curr]
        if inh:
            roles.add(inh)
        curr = parent
    for gr in conn.execute(
        "SELECT granted_role FROM role_grants WHERE tenant_id = ? AND user_id = ? AND active = 1",
        (tenant_id, user_id),
    ):
        roles.add(gr["granted_role"])
    return roles


def resolve_base_and_explicit_roles(db_path: str, tenant_id: str, user_id: str, conn=None) -> set[str]:
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        return _native_roles(conn, tenant_id, user_id)
    finally:
        if own:
            conn.close()


def _valid_grantors(conn, tenant_id: str, grantee: str, role: str | None, at_ts: int) -> list[tuple[str, str]]:
    """返回 (grantor, role)：窗口有效、记录 active、委托人账号 active 的上游一跳。"""
    sql = (
        "SELECT d.grantor_user_id AS g, d.delegated_role AS r FROM delegation_grants d "
        "JOIN users u ON u.tenant_id = d.tenant_id AND u.user_id = d.grantor_user_id AND u.active = 1 "
        "WHERE d.tenant_id = ? AND d.grantee_user_id = ? AND d.active = 1 "
        "AND d.starts_at <= ? AND ? < d.expires_at"
    )
    params: list[Any] = [tenant_id, grantee, at_ts, at_ts]
    if role is not None:
        sql += " AND d.delegated_role = ?"
        params.append(role)
    return [(r["g"], r["r"]) for r in conn.execute(sql, params)]


def _collect_upstream_grantors(
    db_path: str, tenant_id: str, grantee_user_id: str, role_name: str, at_ts: int, depth: int = 0, conn=None
) -> list[tuple[str, int]]:
    """迭代广度回溯（visited 防环，深度上限 MAX_DELEGATION_HOPS）。返回 (上游委托人, 跳数)。"""
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        out: list[tuple[str, int]] = []
        seen = {grantee_user_id}
        frontier = [grantee_user_id]
        hop = depth
        while frontier and hop < MAX_DELEGATION_HOPS:
            hop += 1
            nxt: list[str] = []
            for node in frontier:
                for g, _ in _valid_grantors(conn, tenant_id, node, role_name, at_ts):
                    out.append((g, hop))
                    if g not in seen:
                        seen.add(g)
                        nxt.append(g)
            frontier = nxt
        return out
    finally:
        if own:
            conn.close()


def resolve_active_delegated_roles(
    db_path: str, tenant_id: str, grantee_user_id: str, at_ts: int, conn=None
) -> set[str]:
    """at_ts 时刻对受托人生效的借调角色：整链每段窗口有效且 active，源头当前原生持有该角色；上限 2 跳。"""
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        cands = {r for _, r in _valid_grantors(conn, tenant_id, grantee_user_id, None, at_ts)}
        if not cands:
            return set()
        org_map = load_org_map(conn, tenant_id)
        native_cache: dict[str, set[str]] = {}

        def native(uid: str) -> set[str]:
            if uid not in native_cache:
                native_cache[uid] = _native_roles(conn, tenant_id, uid, org_map)
            return native_cache[uid]

        effective: set[str] = set()
        for role in cands:
            for src, hop in _collect_upstream_grantors(db_path, tenant_id, grantee_user_id, role, at_ts, conn=conn):
                if 1 <= hop <= MAX_DELEGATION_HOPS and role in native(src):
                    effective.add(role)
                    break
        return effective
    finally:
        if own:
            conn.close()


def create_or_revoke_delegation(
    db_path: str,
    tenant_id: str,
    actor_user_id: str,
    actor_roles: set[str],
    *,
    grantor_user_id: str,
    grantee_user_id: str,
    delegated_role: str,
    starts_at: int,
    expires_at: int,
    action: str = "create",
    now_ts: int | None = None,
) -> dict[str, Any]:
    """创建或撤销借调委托（原生持有人发起一级，或有效一级受托人发起二级）。"""
    if delegated_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {delegated_role}")
    if actor_user_id != grantor_user_id and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_user_id == grantee_user_id:
        raise ValueError("Cannot delegate role to self")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            u_check = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
                (tenant_id, grantor_user_id, grantee_user_id),
            ).fetchone()
            if not u_check or int(u_check["cnt"]) < 2:
                raise LookupError("Grantor or grantee not found in tenant")

            if action == "create":
                if expires_at <= starts_at:
                    raise ValueError("expires_at must be greater than starts_at")
                org_map = load_org_map(conn, tenant_id)
                can_delegate = delegated_role in _native_roles(conn, tenant_id, grantor_user_id, org_map)
                if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                    for src, hop in _collect_upstream_grantors(
                        db_path, tenant_id, grantor_user_id, delegated_role, eval_ts, conn=conn
                    ):
                        if hop == 1 and delegated_role in _native_roles(conn, tenant_id, src, org_map):
                            can_delegate = True
                            break
                if not can_delegate:
                    raise PermissionError("Grantor does not possess delegatable role within hop limit")
                conn.execute(
                    "INSERT INTO delegation_grants("
                    "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    (tenant_id, grantor_user_id, grantee_user_id, delegated_role, int(starts_at), int(expires_at), eval_ts),
                )
                affected = 1
            elif action == "revoke":
                cur = conn.execute(
                    "UPDATE delegation_grants SET active = 0 "
                    "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
                    (tenant_id, grantor_user_id, grantee_user_id, delegated_role),
                )
                affected = cur.rowcount
            else:
                raise ValueError("action must be 'create' or 'revoke'")
    finally:
        conn.close()

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_user_id,
        "grantee_user_id": grantee_user_id,
        "delegated_role": delegated_role,
        "action": action,
        "affected": affected,
    }
