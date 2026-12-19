# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）、防环路与纪元缓存核验模块。"""
from __future__ import annotations

import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import get_db_connection
from .runtime import get_tenant_runtime, strict_int


class PermSnapshot:
    """租户权限、组织树与活跃借调边的紧凑内存快照（按 perm_epoch 失效）。"""

    __slots__ = (
        "epoch",
        "org_parent",
        "org_role",
        "org_lineage",
        "users",
        "native_roles",
        "incoming_delegations",
    )

    def __init__(
        self,
        epoch: int,
        org_parent: dict[str, str | None],
        org_role: dict[str, str | None],
        org_lineage: dict[str, tuple[str, ...]],
        users: dict[str, tuple[str, str, int]],
        native_roles: dict[str, frozenset[str]],
        incoming_delegations: dict[str, list[tuple[str, str, int, int]]],
    ) -> None:
        self.epoch = epoch
        self.org_parent = org_parent
        self.org_role = org_role
        self.org_lineage = org_lineage
        self.users = users
        self.native_roles = native_roles
        self.incoming_delegations = incoming_delegations


def get_perm_snapshot(db_path: str, tenant_id: str) -> PermSnapshot:
    rt = get_tenant_runtime(db_path, tenant_id)
    snap: PermSnapshot | None = rt.perm_cache
    if snap is not None and snap.epoch == rt.perm_epoch:
        return snap

    with rt.meta_lock:
        snap = rt.perm_cache
        if snap is not None and snap.epoch == rt.perm_epoch:
            return snap

        epoch = rt.perm_epoch
        with get_db_connection(db_path) as conn:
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

        org_parent: dict[str, str | None] = {}
        org_role: dict[str, str | None] = {}
        for r in org_rows:
            nid = str(r["node_id"])
            org_parent[nid] = str(r["parent_node_id"]) if r["parent_node_id"] else None
            org_role[nid] = str(r["inherited_role"]) if r["inherited_role"] else None

        org_lineage: dict[str, tuple[str, ...]] = {}
        for nid in org_parent:
            chain: list[str] = []
            visited: set[str] = set()
            curr: str | None = nid
            while curr and curr not in visited:
                visited.add(curr)
                chain.append(curr)
                curr = org_parent.get(curr)
            org_lineage[nid] = tuple(chain)

        explicit_by_user: dict[str, set[str]] = {}
        for r in grant_rows:
            explicit_by_user.setdefault(str(r["user_id"]), set()).add(str(r["granted_role"]))

        users: dict[str, tuple[str, str, int]] = {}
        native_roles: dict[str, frozenset[str]] = {}
        for r in user_rows:
            uid = str(r["user_id"])
            onode = str(r["org_node_id"])
            brole = str(r["base_role"])
            active = int(r["active"])
            users[uid] = (onode, brole, active)
            if active == 1:
                roles = {brole}
                for anc in org_lineage.get(onode, (onode,)):
                    ir = org_role.get(anc)
                    if ir:
                        roles.add(ir)
                ex = explicit_by_user.get(uid)
                if ex:
                    roles.update(ex)
                native_roles[uid] = frozenset(roles)
            else:
                native_roles[uid] = frozenset()

        incoming_delegations: dict[str, list[tuple[str, str, int, int]]] = {}
        for r in del_rows:
            incoming_delegations.setdefault(str(r["grantee_user_id"]), []).append(
                (
                    str(r["grantor_user_id"]),
                    str(r["delegated_role"]),
                    int(r["starts_at"]),
                    int(r["expires_at"]),
                )
            )

        snap = PermSnapshot(
            epoch=epoch,
            org_parent=org_parent,
            org_role=org_role,
            org_lineage=org_lineage,
            users=users,
            native_roles=native_roles,
            incoming_delegations=incoming_delegations,
        )
        rt.perm_cache = snap
        return snap


def resolve_base_and_explicit_roles(db_path: str, tenant_id: str, user_id: str) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    snap = get_perm_snapshot(db_path, tenant_id)
    return set(snap.native_roles.get(user_id, ()))


def _is_user_active(snap: PermSnapshot, user_id: str) -> bool:
    u = snap.users.get(user_id)
    return u is not None and u[2] == 1


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多 MAX_DELEGATION_HOPS=2 跳，带环路免疫）。"""
    snap = get_perm_snapshot(db_path, tenant_id)
    if not _is_user_active(snap, grantee_user_id):
        return set()

    hop1_edges = snap.incoming_delegations.get(grantee_user_id)
    if not hop1_edges:
        return set()

    effective_delegated: set[str] = set()
    for grantor1, role_name, s1, e1 in hop1_edges:
        if role_name in effective_delegated:
            continue
        if not (s1 <= at_ts < e1):
            continue
        if grantor1 == grantee_user_id or not _is_user_active(snap, grantor1):
            continue
        if role_name in snap.native_roles.get(grantor1, ()):
            effective_delegated.add(role_name)
            continue

        # 2 跳受控转借调核验（带 visited 防有向环路死循环）
        if MAX_DELEGATION_HOPS >= 2:
            hop2_edges = snap.incoming_delegations.get(grantor1)
            if not hop2_edges:
                continue
            visited = {grantee_user_id, grantor1}
            for grantor2, role2, s2, e2 in hop2_edges:
                if role2 != role_name:
                    continue
                if not (s2 <= at_ts < e2):
                    continue
                if grantor2 in visited or not _is_user_active(snap, grantor2):
                    continue
                if role_name in snap.native_roles.get(grantor2, ()):
                    effective_delegated.add(role_name)
                    break

    return effective_delegated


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
    if not grantor_user_id or not grantee_user_id:
        raise ValueError("grantor_user_id and grantee_user_id are required")
    if grantor_user_id == grantee_user_id:
        raise ValueError("Cannot delegate role to self")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    rt = get_tenant_runtime(db_path, tenant_id)
    snap = get_perm_snapshot(db_path, tenant_id)

    if not _is_user_active(snap, grantor_user_id) or not _is_user_active(snap, grantee_user_id):
        raise LookupError("Grantor or grantee not found in tenant")

    if action == "create":
        s_ts = strict_int(starts_at, field_name="starts_at", min_val=0)
        e_ts = strict_int(expires_at, field_name="expires_at", min_val=1)
        if e_ts <= s_ts:
            raise ValueError("expires_at must be greater than starts_at")

        grantor_native = snap.native_roles.get(grantor_user_id, frozenset())
        can_delegate = delegated_role in grantor_native
        if not can_delegate and MAX_DELEGATION_HOPS >= 2:
            # 仅允许当前有效的一级受托人发起二级转借调，且禁止形成反向环路
            for up_grantor, up_role, us, ue in snap.incoming_delegations.get(grantor_user_id, ()):
                if (
                    up_role == delegated_role
                    and us <= eval_ts < ue
                    and up_grantor != grantee_user_id
                    and _is_user_active(snap, up_grantor)
                    and delegated_role in snap.native_roles.get(up_grantor, ())
                ):
                    can_delegate = True
                    break
        if not can_delegate:
            raise PermissionError("Grantor does not possess delegatable role within hop limit")

        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO delegation_grants("
                "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, grantor_user_id, grantee_user_id, delegated_role, s_ts, e_ts, eval_ts),
            )
            conn.execute("COMMIT")
        affected = 1
    elif action == "revoke":
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE delegation_grants SET active = 0 "
                "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
                (tenant_id, grantor_user_id, grantee_user_id, delegated_role),
            )
            affected = cur.rowcount
            conn.execute("COMMIT")
    else:
        raise ValueError("action must be 'create' or 'revoke'")

    rt.bump_perm_epoch()
    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_user_id,
        "grantee_user_id": grantee_user_id,
        "delegated_role": delegated_role,
        "action": action,
        "affected": affected,
    }
