# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）与有效期内级联资格核验模块。"""
from __future__ import annotations

from dataclasses import dataclass
import pathlib
import time
from typing import Any

from ._runtime import (
    BoundedLRUCache,
    REGISTRY,
    require_clean_str,
    require_strict_int,
)
from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import borrow_connection


@dataclass(slots=True)
class TenantAuthSnapshot:
    auth_epoch: int
    # user_id -> (org_node_id, base_role, active, username, api_token_hash)
    users: dict[str, tuple[str, str, int, str, str]]
    # node_id -> (parent_node_id, inherited_role)
    org_nodes: dict[str, tuple[str | None, str | None]]
    # user_id -> frozenset of原生角色 (base_role + org inherited + active role_grants)
    native_roles: dict[str, frozenset[str]]
    # grantee_user_id -> list of (grantor_user_id, delegated_role, starts_at, expires_at)
    inbound_delegations: dict[str, list[tuple[str, str, int, int]]]
    tenant_status: str
    webhook_secret: str


_AUTH_SNAPSHOT_CACHE = BoundedLRUCache(max_size=128)


def get_tenant_auth_snapshot(db_path: str, tenant_id: str) -> TenantAuthSnapshot | None:
    norm_db = str(pathlib.Path(db_path).resolve())
    _, _, auth_ep, _, _ = REGISTRY.get_epochs(norm_db, tenant_id)
    cache_key = (norm_db, tenant_id)
    cached: TenantAuthSnapshot | None = _AUTH_SNAPSHOT_CACHE.get(cache_key)
    if cached is not None and cached.auth_epoch == auth_ep:
        return cached

    with borrow_connection(norm_db) as conn:
        t_row = conn.execute(
            "SELECT status, webhook_secret FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        if not t_row:
            return None

        org_rows = conn.execute(
            "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        org_nodes: dict[str, tuple[str | None, str | None]] = {
            str(r["node_id"]): (
                str(r["parent_node_id"]) if r["parent_node_id"] else None,
                str(r["inherited_role"]) if r["inherited_role"] else None,
            )
            for r in org_rows
        }

        u_rows = conn.execute(
            "SELECT user_id, username, org_node_id, base_role, api_token_hash, active "
            "FROM users WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        users: dict[str, tuple[str, str, int, str, str]] = {}
        for r in u_rows:
            users[str(r["user_id"])] = (
                str(r["org_node_id"]),
                str(r["base_role"]),
                int(r["active"]),
                str(r["username"]),
                str(r["api_token_hash"]),
            )

        g_rows = conn.execute(
            "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        explicit_grants: dict[str, set[str]] = {}
        for r in g_rows:
            explicit_grants.setdefault(str(r["user_id"]), set()).add(str(r["granted_role"]))

        d_rows = conn.execute(
            "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
            "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
            (tenant_id,),
        ).fetchall()
        inbound: dict[str, list[tuple[str, str, int, int]]] = {}
        for r in d_rows:
            inbound.setdefault(str(r["grantee_user_id"]), []).append(
                (
                    str(r["grantor_user_id"]),
                    str(r["delegated_role"]),
                    int(r["starts_at"]),
                    int(r["expires_at"]),
                )
            )

    # 预计算每个活跃用户的原生角色集合（带环路防护）
    native_roles: dict[str, frozenset[str]] = {}
    for uid, (org_id, base_r, active_flag, _, _) in users.items():
        if active_flag != 1:
            native_roles[uid] = frozenset()
            continue
        rset: set[str] = {base_r}
        curr: str | None = org_id
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            node_info = org_nodes.get(curr)
            if not node_info:
                break
            p_id, inh_role = node_info
            if inh_role:
                rset.add(inh_role)
            curr = p_id
        if uid in explicit_grants:
            rset.update(explicit_grants[uid])
        native_roles[uid] = frozenset(rset)

    snap = TenantAuthSnapshot(
        auth_epoch=auth_ep,
        users=users,
        org_nodes=org_nodes,
        native_roles=native_roles,
        inbound_delegations=inbound,
        tenant_status=str(t_row["status"]),
        webhook_secret=str(t_row["webhook_secret"]),
    )
    _AUTH_SNAPSHOT_CACHE.set(cache_key, snap)
    return snap


def resolve_base_and_explicit_roles(db_path: str, tenant_id: str, user_id: str) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    snap = get_tenant_auth_snapshot(db_path, tenant_id)
    if snap is None:
        return set()
    return set(snap.native_roles.get(user_id, frozenset()))


def _has_valid_delegated_role_at(
    snap: TenantAuthSnapshot,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    max_hops: int = MAX_DELEGATION_HOPS,
) -> bool:
    """带严格 visited 环路免疫与最大跳数限制（MAX_DELEGATION_HOPS=2）的上游时间窗核验。"""
    # BFS / 受限深度搜索：(current_grantee, current_hop, path_visited)
    # 由于 max_hops=2 极小，显式展开 1 跳和 2 跳既零死循环又极速！
    u_info = snap.users.get(grantee_user_id)
    if not u_info or u_info[2] != 1:
        return False

    hop1_edges = snap.inbound_delegations.get(grantee_user_id)
    if not hop1_edges:
        return False

    for grantor1, r1, s1, e1 in hop1_edges:
        if r1 != role_name or not (s1 <= at_ts < e1):
            continue
        if grantor1 == grantee_user_id:
            continue
        g1_info = snap.users.get(grantor1)
        if not g1_info or g1_info[2] != 1:
            continue
        # 1 跳直接命中源头原生持有人
        if role_name in snap.native_roles.get(grantor1, frozenset()):
            return True
        # 2 跳转借调核验（上游一级窗口必须在 at_ts 处于有效期内，且无环路）
        if max_hops >= 2:
            hop2_edges = snap.inbound_delegations.get(grantor1)
            if not hop2_edges:
                continue
            for grantor2, r2, s2, e2 in hop2_edges:
                if r2 != role_name or not (s2 <= at_ts < e2):
                    continue
                if grantor2 == grantee_user_id or grantor2 == grantor1:
                    continue
                g2_info = snap.users.get(grantor2)
                if not g2_info or g2_info[2] != 1:
                    continue
                if role_name in snap.native_roles.get(grantor2, frozenset()):
                    return True
    return False


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多支持 MAX_DELEGATION_HOPS=2 跳传递，防环路且秒级到期零写降级）。"""
    snap = get_tenant_auth_snapshot(db_path, tenant_id)
    if snap is None:
        return set()

    inbound = snap.inbound_delegations.get(grantee_user_id)
    if not inbound:
        return set()

    candidate_roles = {
        role_name
        for _, role_name, s_ts, e_ts in inbound
        if s_ts <= at_ts < e_ts
    }
    effective: set[str] = set()
    for role_name in candidate_roles:
        if _has_valid_delegated_role_at(snap, grantee_user_id, role_name, at_ts, MAX_DELEGATION_HOPS):
            effective.add(role_name)
    return effective


def _would_introduce_delegation_cycle(
    snap: TenantAuthSnapshot,
    grantor_user_id: str,
    grantee_user_id: str,
    delegated_role: str,
) -> bool:
    """检测新增 grantor -> grantee 的活跃委托边是否会在当前活跃委托图中构成有向环路（即 grantor 是否可达自 grantee）。"""
    if grantor_user_id == grantee_user_id:
        return True
    # inbound_delegations 记录的是 grantee -> [(grantor, role, ...)]
    # 若存在从 grantee 到 grantor 的委托路径，则反向从 grantor 沿 inbound 回溯必然遇到 grantee
    visited: set[str] = {grantor_user_id}
    stack: list[str] = [grantor_user_id]
    while stack:
        curr = stack.pop()
        for up_grantor, r_name, _, _ in snap.inbound_delegations.get(curr, ()):
            if r_name != delegated_role:
                continue
            if up_grantor == grantee_user_id:
                return True
            if up_grantor not in visited:
                visited.add(up_grantor)
                stack.append(up_grantor)
    return False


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
    """创建或撤销跨部门角色借调委托（支持原生持有人发起一级借调，或有效一级受托人发起二级转借调，严格拦截环路与超跳数）。"""
    grantor_uid = require_clean_str(grantor_user_id, "grantor_user_id")
    grantee_uid = require_clean_str(grantee_user_id, "grantee_user_id")
    role_str = require_clean_str(delegated_role, "delegated_role")
    act_str = require_clean_str(action, "action")

    if role_str not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {role_str}")
    if actor_user_id != grantor_uid and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_uid == grantee_uid:
        raise ValueError("Cannot delegate role to self")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        snap = get_tenant_auth_snapshot(norm_db, tenant_id)
        if snap is None:
            raise LookupError("Tenant not found")
        g_info = snap.users.get(grantor_uid)
        e_info = snap.users.get(grantee_uid)
        if not g_info or g_info[2] != 1 or not e_info or e_info[2] != 1:
            raise LookupError("Grantor or grantee not found in tenant")

        if act_str == "create":
            s_val = require_strict_int(starts_at, "starts_at", min_val=0)
            e_val = require_strict_int(expires_at, "expires_at", min_val=1)
            if e_val <= s_val:
                raise ValueError("expires_at must be greater than starts_at")

            if _would_introduce_delegation_cycle(snap, grantor_uid, grantee_uid, role_str):
                raise ValueError("Delegation cycle detected")

            grantor_native = snap.native_roles.get(grantor_uid, frozenset())
            can_delegate = role_str in grantor_native
            if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                # 必须是有效 1 跳受托人（上游为原生持有人且当前处于有效窗口内）
                can_delegate = _has_valid_delegated_role_at(
                    snap,
                    grantor_uid,
                    role_str,
                    eval_ts,
                    max_hops=1,
                )
            if not can_delegate:
                raise PermissionError("Grantor does not possess delegatable role within hop limit")

            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO delegation_grants("
                    "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    (tenant_id, grantor_uid, grantee_uid, role_str, s_val, e_val, eval_ts),
                )
                conn.execute("COMMIT")
            affected = 1
        elif act_str == "revoke":
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE delegation_grants SET active = 0 "
                    "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
                    (tenant_id, grantor_uid, grantee_uid, role_str),
                )
                affected = cur.rowcount
                conn.execute("COMMIT")
        else:
            raise ValueError("action must be 'create' or 'revoke'")

        REGISTRY.bump_auth_epoch(norm_db, tenant_id)

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_uid,
        "grantee_user_id": grantee_uid,
        "delegated_role": role_str,
        "action": act_str,
        "affected": affected,
    }
