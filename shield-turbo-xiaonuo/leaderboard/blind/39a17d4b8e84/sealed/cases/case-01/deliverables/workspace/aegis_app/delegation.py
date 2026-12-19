# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（最多 2 跳受控转借调、零写时效过期与防环路 BFS）。"""
from __future__ import annotations

from collections import deque
import time
from typing import Any, Callable

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import open_connection
from .validators import parse_strict_int, parse_strict_str


def resolve_base_and_explicit_roles(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    runtime: Any | None = None,
) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    if runtime is not None:
        return set(runtime.get_perm_state(tenant_id).get_native_roles(user_id))

    conn = open_connection(db_path, read_only=True)
    try:
        u_row = conn.execute(
            "SELECT org_node_id, base_role, active FROM users WHERE tenant_id = ? AND user_id = ?",
            (tenant_id, user_id),
        ).fetchone()
        if not u_row or not u_row["active"]:
            return set()

        roles: set[str] = {u_row["base_role"]}
        curr: str | None = u_row["org_node_id"]
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            n_row = conn.execute(
                "SELECT parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            if not n_row:
                break
            if n_row["inherited_role"]:
                roles.add(n_row["inherited_role"])
            curr = n_row["parent_node_id"]

        g_rows = conn.execute(
            "SELECT granted_role FROM role_grants WHERE tenant_id = ? AND user_id = ? AND active = 1",
            (tenant_id, user_id),
        ).fetchall()
        for gr in g_rows:
            roles.add(gr["granted_role"])
        return roles
    finally:
        conn.close()


def _has_valid_upstream_db(
    conn: Any,
    tenant_id: str,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    max_hops: int,
) -> bool:
    if max_hops <= 0:
        return False
    visited: set[str] = {grantee_user_id}
    queue: deque[tuple[str, int]] = deque([(grantee_user_id, 0)])
    native_cache: dict[str, set[str]] = {}

    def _native(uid: str) -> set[str]:
        hit = native_cache.get(uid)
        if hit is not None:
            return hit
        u_row = conn.execute(
            "SELECT org_node_id, base_role, active FROM users WHERE tenant_id = ? AND user_id = ?",
            (tenant_id, uid),
        ).fetchone()
        if not u_row or not int(u_row["active"]):
            native_cache[uid] = set()
            return set()
        roles: set[str] = {u_row["base_role"]}
        curr: str | None = u_row["org_node_id"]
        seen_n: set[str] = set()
        while curr and curr not in seen_n:
            seen_n.add(curr)
            n_row = conn.execute(
                "SELECT parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                (tenant_id, curr),
            ).fetchone()
            if not n_row:
                break
            if n_row["inherited_role"]:
                roles.add(n_row["inherited_role"])
            curr = n_row["parent_node_id"]
        for gr in conn.execute(
            "SELECT granted_role FROM role_grants WHERE tenant_id = ? AND user_id = ? AND active = 1",
            (tenant_id, uid),
        ).fetchall():
            roles.add(gr["granted_role"])
        native_cache[uid] = roles
        return roles

    while queue:
        curr_uid, depth = queue.popleft()
        if depth >= max_hops:
            continue
        d_rows = conn.execute(
            "SELECT grantor_user_id FROM delegation_grants "
            "WHERE tenant_id = ? AND grantee_user_id = ? AND delegated_role = ? "
            "AND active = 1 AND starts_at <= ? AND expires_at > ?",
            (tenant_id, curr_uid, role_name, at_ts, at_ts),
        ).fetchall()
        next_depth = depth + 1
        for dr in d_rows:
            gid = str(dr["grantor_user_id"])
            if gid in visited:
                continue
            g_native = _native(gid)
            if not g_native:
                continue
            if role_name in g_native:
                return True
            if next_depth < max_hops:
                visited.add(gid)
                queue.append((gid, next_depth))
    return False


def _would_create_cycle_db(
    conn: Any,
    tenant_id: str,
    grantor_user_id: str,
    grantee_user_id: str,
    role_name: str,
    starts_at: int,
    expires_at: int,
) -> bool:
    if grantor_user_id == grantee_user_id:
        return True
    visited: set[str] = {grantee_user_id}
    queue: deque[str] = deque([grantee_user_id])
    while queue:
        curr = queue.popleft()
        rows = conn.execute(
            "SELECT grantee_user_id FROM delegation_grants "
            "WHERE tenant_id = ? AND grantor_user_id = ? AND delegated_role = ? "
            "AND active = 1 AND expires_at > ? AND starts_at < ?",
            (tenant_id, curr, role_name, starts_at, expires_at),
        ).fetchall()
        for r in rows:
            nxt = str(r["grantee_user_id"])
            if nxt == grantor_user_id:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
    *,
    runtime: Any | None = None,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多 2 跳，防环路、上游过期自动降级）。"""
    if runtime is not None:
        return runtime.get_perm_state(tenant_id).resolve_active_delegated_roles(grantee_user_id, int(at_ts))

    conn = open_connection(db_path, read_only=True)
    try:
        d_rows = conn.execute(
            "SELECT DISTINCT delegated_role FROM delegation_grants "
            "WHERE tenant_id = ? AND grantee_user_id = ? AND active = 1 AND starts_at <= ? AND expires_at > ?",
            (tenant_id, grantee_user_id, int(at_ts), int(at_ts)),
        ).fetchall()
        effective: set[str] = set()
        for dr in d_rows:
            role_name = str(dr["delegated_role"])
            if _has_valid_upstream_db(conn, tenant_id, grantee_user_id, role_name, int(at_ts), MAX_DELEGATION_HOPS):
                effective.add(role_name)
        return effective
    finally:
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    """创建或撤销跨部门角色借调委托（严格禁环路、禁超跳数与越权）。"""
    clean_grantor = parse_strict_str(grantor_user_id, "grantor_user_id", max_len=128)
    clean_grantee = parse_strict_str(grantee_user_id, "grantee_user_id", max_len=128)
    clean_role = parse_strict_str(delegated_role, "delegated_role", max_len=64)
    clean_action = parse_strict_str(action, "action", default="create", max_len=16)

    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {clean_role}")
    if actor_user_id != clean_grantor and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if clean_grantor == clean_grantee:
        raise ValueError("Cannot delegate role to self")
    if clean_action not in ("create", "revoke"):
        raise ValueError("action must be 'create' or 'revoke'")

    s_ts = 0
    e_ts = 0
    if clean_action == "create":
        s_ts = parse_strict_int(starts_at, "starts_at", min_val=0)
        e_ts = parse_strict_int(expires_at, "expires_at", min_val=1)
        if e_ts <= s_ts:
            raise ValueError("expires_at must be greater than starts_at")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    affected = 0

    def _apply(conn: Any) -> int:
        u_check = conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
            (tenant_id, clean_grantor, clean_grantee),
        ).fetchone()
        if not u_check or int(u_check["cnt"]) < 2:
            raise LookupError("Grantor or grantee not found in tenant")

        if clean_action == "create":
            # 事务内直接校验实时权限与环路，避免并发竞态产生委托环
            can_del = False
            u_row = conn.execute(
                "SELECT org_node_id, base_role, active FROM users WHERE tenant_id = ? AND user_id = ?",
                (tenant_id, clean_grantor),
            ).fetchone()
            if u_row and int(u_row["active"]):
                native: set[str] = {u_row["base_role"]}
                curr_n: str | None = u_row["org_node_id"]
                seen_n: set[str] = set()
                while curr_n and curr_n not in seen_n:
                    seen_n.add(curr_n)
                    nr = conn.execute(
                        "SELECT parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ? AND node_id = ?",
                        (tenant_id, curr_n),
                    ).fetchone()
                    if not nr:
                        break
                    if nr["inherited_role"]:
                        native.add(nr["inherited_role"])
                    curr_n = nr["parent_node_id"]
                for gr in conn.execute(
                    "SELECT granted_role FROM role_grants WHERE tenant_id = ? AND user_id = ? AND active = 1",
                    (tenant_id, clean_grantor),
                ).fetchall():
                    native.add(gr["granted_role"])
                can_del = clean_role in native
            if not can_del and MAX_DELEGATION_HOPS >= 2:
                can_del = _has_valid_upstream_db(conn, tenant_id, clean_grantor, clean_role, eval_ts, MAX_DELEGATION_HOPS - 1)
            if not can_del:
                raise PermissionError("Grantor does not possess delegatable role within hop limit")
            if _would_create_cycle_db(conn, tenant_id, clean_grantor, clean_grantee, clean_role, s_ts, e_ts):
                raise ValueError("Delegation cycle detected")
            conn.execute(
                "INSERT INTO delegation_grants("
                "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, clean_grantor, clean_grantee, clean_role, s_ts, e_ts, eval_ts),
            )
            return 1

        cur = conn.execute(
            "UPDATE delegation_grants SET active = 0 "
            "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
            (tenant_id, clean_grantor, clean_grantee, clean_role),
        )
        return cur.rowcount

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [lambda: runtime.invalidate_perm_state(tenant_id)]
        with runtime.write_transaction(on_commit=callbacks) as conn:
            affected = _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            affected = _apply(conn)
            conn.commit()
        finally:
            conn.close()

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": clean_grantor,
        "grantee_user_id": clean_grantee,
        "delegated_role": clean_role,
        "action": clean_action,
        "affected": affected,
    }
