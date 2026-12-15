# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）与有效期内级联资格核验模块。"""
from __future__ import annotations

import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import db_conn, immediate_transaction
from .state import GatewayState, TenantRuntime, ephemeral_state


def _runtime(db_path: str, tenant_id: str, state: GatewayState | None) -> TenantRuntime:
    st = state if isinstance(state, GatewayState) else ephemeral_state(db_path)
    return st.runtime(tenant_id)


def _resolve_base_unlocked(rt: TenantRuntime, user_id: str) -> set[str]:
    u_row = rt.users.get(user_id)
    if not u_row or not u_row["active"]:
        return set()
    roles: set[str] = {u_row["base_role"]}
    curr = u_row["org_node_id"]
    visited: set[str] = set()
    while curr and curr not in visited:
        visited.add(curr)
        node = rt.org_nodes.get(curr)
        if node is None:
            break
        parent, inherited = node
        if inherited:
            roles.add(inherited)
        curr = parent
    roles.update(rt.user_grants.get(user_id, ()))
    return roles


def _build_active_edges(rt: TenantRuntime) -> dict[str, list[list[Any]]]:
    by_grantee: dict[str, list[list[Any]]] = {}
    for row in rt.delegations:
        by_grantee.setdefault(row[1], []).append(row)
    return by_grantee


def _collect_upstream_unlocked(
    rt: TenantRuntime,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    max_depth: int = MAX_DELEGATION_HOPS,
) -> list[tuple[str, int]]:
    """深度受限的 BFS 上游委托链回溯：防环路、防指数膨胀，只返回 1..MAX_HOPS 跳路径。"""
    by_grantee = _build_active_edges(rt)
    discovered: list[tuple[str, int]] = []
    visited: set[str] = {grantee_user_id}
    frontier: list[tuple[str, int]] = [(grantee_user_id, 0)]
    while frontier:
        next_frontier: list[tuple[str, int]] = []
        for curr, depth in frontier:
            if depth >= max_depth:
                continue
            for row in by_grantee.get(curr, ()):
                grantor, _grantee, d_role, starts_at, expires_at = row
                if d_role != role_name:
                    continue
                if not (starts_at <= at_ts < expires_at):
                    continue
                gid = str(grantor)
                if gid in visited:
                    continue
                u_row = rt.users.get(gid)
                if not u_row or not u_row["active"]:
                    continue
                visited.add(gid)
                next_hop = depth + 1
                discovered.append((gid, next_hop))
                next_frontier.append((gid, next_hop))
        frontier = next_frontier
    return discovered


def resolve_base_and_explicit_roles(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    _state: GatewayState | None = None,
) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    with rt.rwlock.read():
        return _resolve_base_unlocked(rt, user_id)


def _collect_upstream_grantors(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    depth: int = 0,
    *,
    _state: GatewayState | None = None,
) -> list[tuple[str, int]]:
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    with rt.rwlock.read():
        rows = _collect_upstream_unlocked(rt, grantee_user_id, role_name, at_ts)
    if depth:
        rows = [(uid, hop + depth) for uid, hop in rows if hop + depth <= MAX_DELEGATION_HOPS]
    return rows


def _resolve_delegated_unlocked(
    rt: TenantRuntime,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    candidate_roles: set[str] = set()
    for row in rt.delegations:
        _grantor, grantee, d_role, starts_at, expires_at = row
        if grantee == grantee_user_id and starts_at <= at_ts < expires_at:
            candidate_roles.add(str(d_role))
    effective: set[str] = set()
    for role_name in candidate_roles:
        upstream_chain = _collect_upstream_unlocked(rt, grantee_user_id, role_name, at_ts)
        for src_uid, hop_dist in upstream_chain:
            if 1 <= hop_dist <= MAX_DELEGATION_HOPS:
                if role_name in _resolve_base_unlocked(rt, src_uid):
                    effective.add(role_name)
                    break
    return effective


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
    *,
    _state: GatewayState | None = None,
) -> set[str]:
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    with rt.rwlock.read():
        return _resolve_delegated_unlocked(rt, grantee_user_id, int(at_ts))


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
    _state: GatewayState | None = None,
) -> dict[str, Any]:
    """创建或撤销跨部门角色借调委托（支持原生持有人发起一级借调，或有效一级受托人发起二级转借调）。"""
    if delegated_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {delegated_role}")
    if actor_user_id != grantor_user_id and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_user_id == grantee_user_id:
        raise ValueError("Cannot delegate role to self")

    eval_ts = int(now_ts if now_ts is not None else time.time())
    rt = _runtime(db_path, tenant_id, _state)
    rt.ensure_core()
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                u_check = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
                    (tenant_id, grantor_user_id, grantee_user_id),
                ).fetchone()
                if not u_check or int(u_check["cnt"]) < 2:
                    raise LookupError("Grantor or grantee not found in tenant")
                if action == "create":
                    if expires_at <= starts_at:
                        raise ValueError("expires_at must be greater than starts_at")
                    grantor_native = _resolve_base_unlocked(rt, grantor_user_id)
                    can_delegate = delegated_role in grantor_native
                    if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                        upstream = _collect_upstream_unlocked(
                            rt, grantor_user_id, delegated_role, eval_ts
                        )
                        can_delegate = any(
                            hop == 1 and delegated_role in _resolve_base_unlocked(rt, src_uid)
                            for src_uid, hop in upstream
                        )
                    if not can_delegate:
                        raise PermissionError("Grantor does not possess delegatable role within hop limit")
                    # 有向环路防护：禁止 grantee 已在现有委托图中可达 grantor 时再造环
                    outgoing: dict[str, list[str]] = {}
                    for row in rt.delegations:
                        if row[2] == delegated_role:
                            outgoing.setdefault(str(row[0]), []).append(str(row[1]))
                    seen: set[str] = {grantee_user_id}
                    stack = [grantee_user_id]
                    creates_cycle = False
                    while stack:
                        cur = stack.pop()
                        for nxt in outgoing.get(cur, ()):
                            if nxt == grantor_user_id:
                                creates_cycle = True
                                break
                            if nxt not in seen:
                                seen.add(nxt)
                                stack.append(nxt)
                        if creates_cycle:
                            break
                    if creates_cycle:
                        raise ValueError("Delegation cycle detected")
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
            # 事务提交成功后同步增量更新内存缓存
            if action == "create":
                rt.delegations.append(
                    [grantor_user_id, grantee_user_id, delegated_role, int(starts_at), int(expires_at)]
                )
            else:
                rt.delegations = [
                    row
                    for row in rt.delegations
                    if not (
                        row[0] == grantor_user_id
                        and row[1] == grantee_user_id
                        and row[2] == delegated_role
                    )
                ]

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_user_id,
        "grantee_user_id": grantee_user_id,
        "delegated_role": delegated_role,
        "action": action,
        "affected": affected,
    }
