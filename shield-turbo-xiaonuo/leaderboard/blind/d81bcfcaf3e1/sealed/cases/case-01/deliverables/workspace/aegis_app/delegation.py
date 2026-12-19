# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（最多二级受控转借调）、防环路检测与实时时效级联核验模块。"""
from __future__ import annotations

import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import TenantRuntime, get_runtime, pooled_connection, write_transaction
from .middleware import parse_strict_int, validate_safe_id


class _UserRec:
    __slots__ = ("username", "org_node_id", "base_role", "api_token_hash", "active")

    def __init__(
        self,
        username: str,
        org_node_id: str,
        base_role: str,
        api_token_hash: str,
        active: bool,
    ) -> None:
        self.username = username
        self.org_node_id = org_node_id
        self.base_role = base_role
        self.api_token_hash = api_token_hash
        self.active = active


class _DelegationEdge:
    __slots__ = ("grantor_user_id", "delegated_role", "starts_at", "expires_at")

    def __init__(
        self,
        grantor_user_id: str,
        delegated_role: str,
        starts_at: int,
        expires_at: int,
    ) -> None:
        self.grantor_user_id = grantor_user_id
        self.delegated_role = delegated_role
        self.starts_at = starts_at
        self.expires_at = expires_at


class _TenantPermState:
    """单租户权限与委托图内存快照（仅随 perm_epoch 变更，与文档倒排索引/ACL 完全解耦）。"""

    __slots__ = (
        "org_nodes",
        "users",
        "explicit_grants",
        "incoming_delegations",
        "native_roles_cache",
    )

    def __init__(
        self,
        org_nodes: dict[str, tuple[str | None, str | None]],
        users: dict[str, _UserRec],
        explicit_grants: dict[str, set[str]],
        incoming_delegations: dict[str, list[_DelegationEdge]],
    ) -> None:
        self.org_nodes = org_nodes
        self.users = users
        self.explicit_grants = explicit_grants
        self.incoming_delegations = incoming_delegations
        self.native_roles_cache: dict[str, frozenset[str]] = {}

    def get_native_roles(self, user_id: str) -> frozenset[str]:
        cached = self.native_roles_cache.get(user_id)
        if cached is not None:
            return cached
        u = self.users.get(user_id)
        if u is None or not u.active:
            res = frozenset()
            self.native_roles_cache[user_id] = res
            return res
        roles: set[str] = {u.base_role}
        curr: str | None = u.org_node_id
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            node = self.org_nodes.get(curr)
            if node is None:
                break
            parent_id, inherited_role = node
            if inherited_role:
                roles.add(inherited_role)
            curr = parent_id
        explicit = self.explicit_grants.get(user_id)
        if explicit:
            roles.update(explicit)
        res = frozenset(roles)
        self.native_roles_cache[user_id] = res
        return res

    def _has_upstream_path_to(
        self,
        start_user_id: str,
        target_user_id: str,
        role_name: str,
    ) -> bool:
        """沿同角色活跃委托边向上游 DFS 检测是否存在环路（带 visited 防已有环）。"""
        stack: list[str] = [start_user_id]
        visited: set[str] = set()
        while stack:
            curr = stack.pop()
            if curr == target_user_id:
                return True
            if curr in visited:
                continue
            visited.add(curr)
            for edge in self.incoming_delegations.get(curr, ()):
                if edge.delegated_role == role_name and edge.grantor_user_id not in visited:
                    stack.append(edge.grantor_user_id)
        return False

    def collect_active_upstream(
        self,
        grantee_user_id: str,
        role_name: str,
        at_ts: int,
        max_hops: int = MAX_DELEGATION_HOPS,
    ) -> list[tuple[str, int]]:
        """在时间点 at_ts 沿有效边向上游回溯，严格防环路与深度截断（<= max_hops）。"""
        if max_hops <= 0:
            return []
        discovered: list[tuple[str, int]] = []
        # (curr_user, depth, path_visited) 仅追踪当前路径防环，同时限制最大深度为 max_hops=2
        stack: list[tuple[str, int, frozenset[str]]] = [
            (grantee_user_id, 0, frozenset((grantee_user_id,)))
        ]
        while stack:
            curr, depth, path_seen = stack.pop()
            if depth >= max_hops:
                continue
            edges = self.incoming_delegations.get(curr)
            if not edges:
                continue
            next_hop = depth + 1
            for edge in edges:
                if edge.delegated_role != role_name:
                    continue
                if not (edge.starts_at <= at_ts < edge.expires_at):
                    continue
                gid = edge.grantor_user_id
                if gid in path_seen:
                    continue
                u = self.users.get(gid)
                if u is None or not u.active:
                    continue
                discovered.append((gid, next_hop))
                if next_hop < max_hops:
                    stack.append((gid, next_hop, path_seen | {gid}))
        return discovered

    def resolve_delegated_roles(self, grantee_user_id: str, at_ts: int) -> set[str]:
        """实时核验 at_ts 时刻有效的 1~2 跳借调角色（上游到期/撤权零写即失效）。"""
        u_self = self.users.get(grantee_user_id)
        if u_self is None or not u_self.active:
            return set()
        direct_edges = self.incoming_delegations.get(grantee_user_id)
        if not direct_edges:
            return set()

        effective: set[str] = set()
        candidate_roles: set[str] = set()
        for edge in direct_edges:
            if edge.starts_at <= at_ts < edge.expires_at:
                candidate_roles.add(edge.delegated_role)

        for role_name in candidate_roles:
            upstream = self.collect_active_upstream(grantee_user_id, role_name, at_ts, MAX_DELEGATION_HOPS)
            for src_uid, hop_dist in upstream:
                if 1 <= hop_dist <= MAX_DELEGATION_HOPS:
                    if role_name in self.get_native_roles(src_uid):
                        effective.add(role_name)
                        break
        return effective


def _ensure_perm_state(db_path: str, tenant_rt: TenantRuntime) -> _TenantPermState:
    state: _TenantPermState | None = tenant_rt.perm_state
    if state is not None:
        return state
    with tenant_rt.perm_lock:
        state = tenant_rt.perm_state
        if state is not None:
            return state
        with pooled_connection(db_path) as conn:
            n_rows = conn.execute(
                "SELECT node_id, parent_node_id, inherited_role FROM org_nodes WHERE tenant_id = ?",
                (tenant_rt.tenant_id,),
            ).fetchall()
            u_rows = conn.execute(
                "SELECT user_id, username, org_node_id, base_role, api_token_hash, active "
                "FROM users WHERE tenant_id = ?",
                (tenant_rt.tenant_id,),
            ).fetchall()
            g_rows = conn.execute(
                "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
                (tenant_rt.tenant_id,),
            ).fetchall()
            d_rows = conn.execute(
                "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
                "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
                (tenant_rt.tenant_id,),
            ).fetchall()

        org_nodes = {
            str(r["node_id"]): (
                str(r["parent_node_id"]) if r["parent_node_id"] else None,
                str(r["inherited_role"]) if r["inherited_role"] else None,
            )
            for r in n_rows
        }
        users = {
            str(r["user_id"]): _UserRec(
                username=str(r["username"]),
                org_node_id=str(r["org_node_id"]),
                base_role=str(r["base_role"]),
                api_token_hash=str(r["api_token_hash"]),
                active=int(r["active"]) == 1,
            )
            for r in u_rows
        }
        explicit_grants: dict[str, set[str]] = {}
        for r in g_rows:
            explicit_grants.setdefault(str(r["user_id"]), set()).add(str(r["granted_role"]))

        incoming_delegations: dict[str, list[_DelegationEdge]] = {}
        for r in d_rows:
            grantee = str(r["grantee_user_id"])
            incoming_delegations.setdefault(grantee, []).append(
                _DelegationEdge(
                    grantor_user_id=str(r["grantor_user_id"]),
                    delegated_role=str(r["delegated_role"]),
                    starts_at=int(r["starts_at"]),
                    expires_at=int(r["expires_at"]),
                )
            )

        state = _TenantPermState(org_nodes, users, explicit_grants, incoming_delegations)
        tenant_rt.perm_state = state
        return state


def get_perm_snapshot(db_path: str, tenant_id: str) -> _TenantPermState:
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    return _ensure_perm_state(db_path, tenant_rt)


def get_user_record_cached(db_path: str, tenant_id: str, user_id: str) -> _UserRec | None:
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_perm_state(db_path, tenant_rt)
    with tenant_rt.perm_lock:
        return state.users.get(user_id)


def resolve_base_and_explicit_roles(db_path: str, tenant_id: str, user_id: str) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予拥有的原生角色集合。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_perm_state(db_path, tenant_rt)
    with tenant_rt.perm_lock:
        return set(state.get_native_roles(user_id))


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多 MAX_DELEGATION_HOPS=2 跳，防环且零写到期降级）。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_perm_state(db_path, tenant_rt)
    with tenant_rt.perm_lock:
        return state.resolve_delegated_roles(grantee_user_id, int(at_ts))


def notify_explicit_role_changed(db_path: str, tenant_id: str, user_id: str) -> None:
    """管理员授予或撤回原生角色后刷新内存权限图并递增 perm_epoch（不碰文档/ACL 缓存）。"""
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    with pooled_connection(db_path) as conn:
        g_rows = conn.execute(
            "SELECT granted_role FROM role_grants WHERE tenant_id = ? AND user_id = ? AND active = 1",
            (tenant_id, user_id),
        ).fetchall()
    new_set = {str(r["granted_role"]) for r in g_rows}
    with tenant_rt.perm_lock:
        state: _TenantPermState | None = tenant_rt.perm_state
        if state is not None:
            if new_set:
                state.explicit_grants[user_id] = new_set
            else:
                state.explicit_grants.pop(user_id, None)
            state.native_roles_cache.pop(user_id, None)
        tenant_rt.perm_epoch += 1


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
    """创建或撤销跨部门角色借调委托（支持 1 跳/2 跳转借调、严格防环与级联校验）。"""
    clean_grantor = validate_safe_id(grantor_user_id, field="grantor_user_id")
    clean_grantee = validate_safe_id(grantee_user_id, field="grantee_user_id")
    clean_role = str(delegated_role or "").strip()
    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {clean_role}")
    if actor_user_id != clean_grantor and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if clean_grantor == clean_grantee:
        raise ValueError("Cannot delegate role to self")

    eval_ts = parse_strict_int(
        now_ts if now_ts is not None else int(time.time()),
        field="now_ts",
    )
    act = str(action or "create").strip().lower()
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = _ensure_perm_state(db_path, tenant_rt)

    # Level 1 租户写锁 -> Level 3 sqlite_write_lock
    with tenant_rt.lock:
        if act == "create":
            s_ts = parse_strict_int(starts_at, field="starts_at", min_val=0)
            e_ts = parse_strict_int(expires_at, field="expires_at", min_val=0)
            if e_ts <= s_ts:
                raise ValueError("expires_at must be greater than starts_at")

            with tenant_rt.perm_lock:
                u_grantor = state.users.get(clean_grantor)
                u_grantee = state.users.get(clean_grantee)
                if u_grantor is None or not u_grantor.active or u_grantee is None or not u_grantee.active:
                    raise LookupError("Grantor or grantee not found in tenant")

                # 环路预检：禁止形成 A -> B -> ... -> A 的有向委托环
                if state._has_upstream_path_to(clean_grantor, clean_grantee, clean_role):
                    raise ValueError("Delegation cycle detected")

                grantor_native = state.get_native_roles(clean_grantor)
                can_delegate = clean_role in grantor_native
                if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                    upstream = state.collect_active_upstream(clean_grantor, clean_role, eval_ts, 1)
                    can_delegate = any(
                        hop == 1 and clean_role in state.get_native_roles(src_uid)
                        for src_uid, hop in upstream
                    )
                if not can_delegate:
                    raise PermissionError("Grantor does not possess delegatable role within hop limit")

            with write_transaction(db_path) as conn:
                conn.execute(
                    "INSERT INTO delegation_grants("
                    "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                    (tenant_id, clean_grantor, clean_grantee, clean_role, s_ts, e_ts, eval_ts),
                )
            with tenant_rt.perm_lock:
                state.incoming_delegations.setdefault(clean_grantee, []).append(
                    _DelegationEdge(clean_grantor, clean_role, s_ts, e_ts)
                )
                tenant_rt.perm_epoch += 1
            affected = 1

        elif act == "revoke":
            with write_transaction(db_path) as conn:
                u_check = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
                    (tenant_id, clean_grantor, clean_grantee),
                ).fetchone()
                if not u_check or int(u_check["cnt"]) < 2:
                    raise LookupError("Grantor or grantee not found in tenant")
                cur = conn.execute(
                    "UPDATE delegation_grants SET active = 0 "
                    "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
                    (tenant_id, clean_grantor, clean_grantee, clean_role),
                )
                affected = cur.rowcount
            with tenant_rt.perm_lock:
                edges = state.incoming_delegations.get(clean_grantee)
                if edges:
                    kept = [
                        e
                        for e in edges
                        if not (e.grantor_user_id == clean_grantor and e.delegated_role == clean_role)
                    ]
                    if kept:
                        state.incoming_delegations[clean_grantee] = kept
                    else:
                        state.incoming_delegations.pop(clean_grantee, None)
                tenant_rt.perm_epoch += 1
        else:
            raise ValueError("action must be 'create' or 'revoke'")

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": clean_grantor,
        "grantee_user_id": clean_grantee,
        "delegated_role": clean_role,
        "action": act,
        "affected": affected,
    }
