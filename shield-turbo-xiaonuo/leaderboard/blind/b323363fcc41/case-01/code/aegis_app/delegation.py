# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）与有效期内级联资格核验模块。"""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import borrow_connection
from .state import get_tenant_state
from .validation import parse_strict_int


class _TenantAuthSnapshot:
    """按 auth_epoch 缓存租户原生角色、组织继承与委托原始区间边（不缓存最终时效结论）。"""

    __slots__ = (
        "auth_epoch",
        "native_roles",
        "active_users",
        "incoming_delegations",
    )

    def __init__(self, auth_epoch: int) -> None:
        self.auth_epoch = auth_epoch
        self.native_roles: dict[str, frozenset[str]] = {}
        self.active_users: frozenset[str] = frozenset()
        # grantee_user_id -> tuple[(grantor_user_id, delegated_role, starts_at, expires_at), ...]
        self.incoming_delegations: dict[str, list[tuple[str, str, int, int]]] = {}


def _get_auth_snapshot(db_path: str, tenant_id: str) -> _TenantAuthSnapshot:
    ts = get_tenant_state(db_path, tenant_id)
    with ts.auth_lock:
        snap: _TenantAuthSnapshot | None = ts.auth_cache
        if snap is not None and snap.auth_epoch == ts.auth_epoch:
            return snap

        with borrow_connection(db_path) as conn:
            org_rows = conn.execute(
                "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchall()
            user_rows = conn.execute(
                "SELECT user_id, org_node_id, base_role, active FROM users WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchall()
            grant_rows = conn.execute(
                "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()
            del_rows = conn.execute(
                "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
                "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
                (tenant_id,),
            ).fetchall()

        org_map = {r["node_id"]: (r["parent_node_id"], r["inherited_role"]) for r in org_rows}
        explicit_map: dict[str, set[str]] = {}
        for gr in grant_rows:
            explicit_map.setdefault(gr["user_id"], set()).add(gr["granted_role"])

        active_users: set[str] = set()
        native_roles: dict[str, frozenset[str]] = {}
        for ur in user_rows:
            if int(ur["active"]) != 1:
                continue
            uid = ur["user_id"]
            active_users.add(uid)
            roles: set[str] = {ur["base_role"]}
            curr = ur["org_node_id"]
            visited: set[str] = set()
            while curr and curr not in visited:
                visited.add(curr)
                info = org_map.get(curr)
                if info is None:
                    break
                parent_id, inh_role = info
                if inh_role:
                    roles.add(inh_role)
                curr = parent_id
            exp = explicit_map.get(uid)
            if exp:
                roles.update(exp)
            native_roles[uid] = frozenset(roles)

        incoming: dict[str, list[tuple[str, str, int, int]]] = {}
        for dr in del_rows:
            s_ts = int(dr["starts_at"])
            e_ts = int(dr["expires_at"])
            if e_ts <= s_ts:
                continue
            incoming.setdefault(str(dr["grantee_user_id"]), []).append(
                (str(dr["grantor_user_id"]), str(dr["delegated_role"]), s_ts, e_ts)
            )

        new_snap = _TenantAuthSnapshot(ts.auth_epoch)
        new_snap.native_roles = native_roles
        new_snap.active_users = frozenset(active_users)
        new_snap.incoming_delegations = incoming
        ts.auth_cache = new_snap
        return new_snap


def invalidate_auth_cache(db_path: str, tenant_id: str) -> None:
    ts = get_tenant_state(db_path, tenant_id)
    with ts.auth_lock:
        ts.auth_epoch += 1


def resolve_base_and_explicit_roles(db_path: str, tenant_id: str, user_id: str) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    snap = _get_auth_snapshot(db_path, tenant_id)
    roles = snap.native_roles.get(user_id)
    return set(roles) if roles else set()


def _has_valid_upstream_role(
    snap: _TenantAuthSnapshot,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    max_hops: int,
) -> bool:
    """带 visited 防环路与最大跳数剪枝的 BFS 核验：在 at_ts 时刻是否存在 1..max_hops 跳有效委托链。"""
    if max_hops < 1:
        return False
    visited: set[str] = {grantee_user_id}
    queue: deque[tuple[str, int]] = deque([(grantee_user_id, 0)])
    active_users = snap.active_users
    native_roles = snap.native_roles
    incoming = snap.incoming_delegations

    while queue:
        curr_uid, depth = queue.popleft()
        if depth >= max_hops:
            continue
        edges = incoming.get(curr_uid)
        if not edges:
            continue
        next_hop = depth + 1
        for grantor_uid, del_role, s_ts, e_ts in edges:
            if del_role != role_name:
                continue
            if not (s_ts <= at_ts < e_ts):
                continue
            if grantor_uid not in active_users:
                continue
            if grantor_uid in visited:
                # 严防委托有向环路死循环
                continue
            src_native = native_roles.get(grantor_uid)
            if src_native and role_name in src_native:
                return True
            if next_hop < max_hops:
                visited.add(grantor_uid)
                queue.append((grantor_uid, next_hop))
    return False


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多支持 MAX_DELEGATION_HOPS=2 跳传递，实时零写降级）。"""
    snap = _get_auth_snapshot(db_path, tenant_id)
    if grantee_user_id not in snap.active_users:
        return set()
    edges = snap.incoming_delegations.get(grantee_user_id)
    if not edges:
        return set()

    candidate_roles = {
        del_role
        for _, del_role, s_ts, e_ts in edges
        if s_ts <= at_ts < e_ts
    }
    if not candidate_roles:
        return set()

    return {
        role_name
        for role_name in candidate_roles
        if _has_valid_upstream_role(snap, grantee_user_id, role_name, at_ts, MAX_DELEGATION_HOPS)
    }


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
    """创建或撤销跨部门角色借调委托（支持原生持有人发起一级借调，或有效一级受托人发起二级转借调）。"""
    if delegated_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {delegated_role}")
    if actor_user_id != grantor_user_id and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_user_id == grantee_user_id:
        raise ValueError("Cannot delegate role to self")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    if action == "create":
        s_ts = parse_strict_int(starts_at, "starts_at")
        e_ts = parse_strict_int(expires_at, "expires_at")
        if e_ts <= s_ts:
            raise ValueError("expires_at must be greater than starts_at")
    else:
        s_ts = 0
        e_ts = 0

    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        u_check = conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
            (tenant_id, grantor_user_id, grantee_user_id),
        ).fetchone()
        if not u_check or int(u_check["cnt"]) < 2:
            conn.execute("ROLLBACK")
            raise LookupError("Grantor or grantee not found in tenant")

        if action == "create":
            snap = _get_auth_snapshot(db_path, tenant_id)
            grantor_native = snap.native_roles.get(grantor_user_id, frozenset())
            can_delegate = delegated_role in grantor_native
            if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                # 只有有效一级受托人（hop=1）才允许再转借调形成二级链
                can_delegate = _has_valid_upstream_role(snap, grantor_user_id, delegated_role, eval_ts, 1)
            if not can_delegate:
                conn.execute("ROLLBACK")
                raise PermissionError("Grantor does not possess delegatable role within hop limit")

            conn.execute(
                "INSERT INTO delegation_grants("
                "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, grantor_user_id, grantee_user_id, delegated_role, s_ts, e_ts, eval_ts),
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
            conn.execute("ROLLBACK")
            raise ValueError("action must be 'create' or 'revoke'")
        conn.execute("COMMIT")

    invalidate_auth_cache(db_path, tenant_id)
    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_user_id,
        "grantee_user_id": grantee_user_id,
        "delegated_role": delegated_role,
        "action": action,
        "affected": affected,
    }
