# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）、防环路 BFS 与解耦权限快照模块。"""
from __future__ import annotations

from collections import deque
import sqlite3
import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .db import GatewayRuntime, open_connection
from .middleware import require_strict_int, require_strict_str


class TenantAuthSnapshot:
    """按 perm_epoch 懒加载的租户紧凑鉴权/组织/借调窗口快照。

    所有借调窗口保留原始 [starts_at, expires_at) 元组，每次请求按实时 eval_ts 精确判定，
    确保上游窗口自然到期即刻零写降级，绝无陈旧 TTL 脏授权。
    """

    __slots__ = (
        "tenant_status",
        "webhook_secret",
        "users",
        "org_lineages",
        "native_roles",
        "delegations_in",
        "delegations_out",
    )

    def __init__(
        self,
        tenant_status: str,
        webhook_secret: str,
        users: dict[str, tuple[int, str, str, str, str]],
        org_lineages: dict[str, tuple[str, ...]],
        native_roles: dict[str, frozenset[str]],
        delegations_in: dict[str, dict[str, tuple[tuple[str, int, int], ...]]],
        delegations_out: dict[str, dict[str, frozenset[str]]],
    ) -> None:
        self.tenant_status = tenant_status
        self.webhook_secret = webhook_secret
        # user_id -> (active, org_node_id, base_role, api_token_hash, username)
        self.users = users
        # node_id -> (node_id, parent_id, ..., root_id)
        self.org_lineages = org_lineages
        # user_id -> frozenset[role_name] (only for active users)
        self.native_roles = native_roles
        # grantee_user_id -> role_name -> tuple[(grantor_user_id, starts_at, expires_at), ...]
        self.delegations_in = delegations_in
        # grantor_user_id -> role_name -> frozenset[grantee_user_id] (for structural cycle checks)
        self.delegations_out = delegations_out

    def is_user_active(self, user_id: str) -> bool:
        info = self.users.get(user_id)
        return info is not None and info[0] == 1

    def get_org_lineage(self, start_node_id: str) -> tuple[str, ...]:
        return self.org_lineages.get(start_node_id, (start_node_id,) if start_node_id else ())

    def resolve_active_delegated_roles(self, grantee_user_id: str, at_ts: int) -> set[str]:
        """有界 BFS（MAX_DELEGATION_HOPS=2 + visited 防环路）核验 1~2 跳借调链实时有效性。"""
        if not self.is_user_active(grantee_user_id):
            return set()
        direct_by_role = self.delegations_in.get(grantee_user_id)
        if not direct_by_role:
            return set()

        effective: set[str] = set()
        for role_name, edges in direct_by_role.items():
            # 先确认存在至少一条当前有效的直接入边
            if not any(s_ts <= at_ts < e_ts and self.is_user_active(gid) for gid, s_ts, e_ts in edges):
                continue
            if self._has_valid_upstream_source(grantee_user_id, role_name, at_ts, MAX_DELEGATION_HOPS):
                effective.add(role_name)
        return effective

    def _has_valid_upstream_source(
        self,
        start_user_id: str,
        role_name: str,
        at_ts: int,
        max_hops: int,
    ) -> bool:
        if max_hops < 1:
            return False
        queue: deque[tuple[str, int]] = deque([(start_user_id, 0)])
        visited: set[str] = {start_user_id}
        while queue:
            curr_uid, depth = queue.popleft()
            if depth >= max_hops:
                continue
            in_map = self.delegations_in.get(curr_uid)
            if not in_map:
                continue
            edges = in_map.get(role_name)
            if not edges:
                continue
            for grantor_uid, s_ts, e_ts in edges:
                if not (s_ts <= at_ts < e_ts):
                    continue
                if grantor_uid in visited or not self.is_user_active(grantor_uid):
                    continue
                if role_name in self.native_roles.get(grantor_uid, ()):
                    return True
                visited.add(grantor_uid)
                if depth + 1 < max_hops:
                    queue.append((grantor_uid, depth + 1))
        return False

    def has_active_hop1_from_native(self, user_id: str, role_name: str, at_ts: int) -> bool:
        """判断 user_id 在 at_ts 时刻是否通过 1 跳有效委托自原生持有人获得 role_name。"""
        if not self.is_user_active(user_id):
            return False
        return self._has_valid_upstream_source(user_id, role_name, at_ts, 1)

    def resolve_effective_permissions(self, user_id: str, at_ts: int) -> tuple[set[str], int]:
        native = self.native_roles.get(user_id)
        if not native:
            return set(), 0
        delegated = self.resolve_active_delegated_roles(user_id, at_ts)
        all_roles = set(native) | delegated
        max_cl = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
        return all_roles, max_cl


def _build_auth_snapshot(conn: sqlite3.Connection, tenant_id: str) -> TenantAuthSnapshot | None:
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
    org_parent: dict[str, str | None] = {}
    org_role: dict[str, str | None] = {}
    for r in org_rows:
        nid = str(r["node_id"])
        org_parent[nid] = str(r["parent_node_id"]) if r["parent_node_id"] else None
        org_role[nid] = str(r["inherited_role"]) if r["inherited_role"] else None

    org_lineages: dict[str, tuple[str, ...]] = {}
    org_inherited_roles: dict[str, frozenset[str]] = {}
    for nid in org_parent:
        chain: list[str] = []
        roles_acc: set[str] = set()
        curr: str | None = nid
        seen: set[str] = set()
        while curr and curr not in seen:
            seen.add(curr)
            chain.append(curr)
            irole = org_role.get(curr)
            if irole:
                roles_acc.add(irole)
            curr = org_parent.get(curr)
        org_lineages[nid] = tuple(chain)
        org_inherited_roles[nid] = frozenset(roles_acc)

    u_rows = conn.execute(
        "SELECT user_id, username, org_node_id, base_role, api_token_hash, active "
        "FROM users WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()
    users: dict[str, tuple[int, str, str, str, str]] = {}
    for r in u_rows:
        users[str(r["user_id"])] = (
            1 if int(r["active"]) == 1 else 0,
            str(r["org_node_id"]),
            str(r["base_role"]),
            str(r["api_token_hash"]),
            str(r["username"]),
        )

    g_rows = conn.execute(
        "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    explicit_grants: dict[str, set[str]] = {}
    for r in g_rows:
        explicit_grants.setdefault(str(r["user_id"]), set()).add(str(r["granted_role"]))

    native_roles: dict[str, frozenset[str]] = {}
    for uid, (act, org_nid, base_role, _, _) in users.items():
        if act != 1:
            continue
        rset: set[str] = {base_role}
        inh = org_inherited_roles.get(org_nid)
        if inh:
            rset.update(inh)
        eg = explicit_grants.get(uid)
        if eg:
            rset.update(eg)
        native_roles[uid] = frozenset(rset)

    d_rows = conn.execute(
        "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
        "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    del_in_mut: dict[str, dict[str, list[tuple[str, int, int]]]] = {}
    del_out_mut: dict[str, dict[str, set[str]]] = {}
    for r in d_rows:
        grantor = str(r["grantor_user_id"])
        grantee = str(r["grantee_user_id"])
        role = str(r["delegated_role"])
        s_ts = int(r["starts_at"])
        e_ts = int(r["expires_at"])
        del_in_mut.setdefault(grantee, {}).setdefault(role, []).append((grantor, s_ts, e_ts))
        del_out_mut.setdefault(grantor, {}).setdefault(role, set()).add(grantee)

    delegations_in: dict[str, dict[str, tuple[tuple[str, int, int], ...]]] = {
        grantee: {role: tuple(edges) for role, edges in rmap.items()}
        for grantee, rmap in del_in_mut.items()
    }
    delegations_out: dict[str, dict[str, frozenset[str]]] = {
        grantor: {role: frozenset(targets) for role, targets in rmap.items()}
        for grantor, rmap in del_out_mut.items()
    }

    return TenantAuthSnapshot(
        tenant_status=str(t_row["status"]),
        webhook_secret=str(t_row["webhook_secret"]),
        users=users,
        org_lineages=org_lineages,
        native_roles=native_roles,
        delegations_in=delegations_in,
        delegations_out=delegations_out,
    )


def get_auth_snapshot(
    db_path: str,
    tenant_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> TenantAuthSnapshot | None:
    if runtime is None:
        conn = open_connection(db_path)
        try:
            return _build_auth_snapshot(conn, tenant_id)
        finally:
            conn.close()

    runtime.check_external_updates()
    with runtime._meta_lock:
        ep = runtime.perm_epochs.get(tenant_id, 0)
        cached = runtime.auth_snapshots.get(tenant_id)
        if cached is not None and cached[0] == ep:
            return cached[1]

    with runtime.read_conn() as conn:
        snap = _build_auth_snapshot(conn, tenant_id)

    with runtime._meta_lock:
        cur_ep = runtime.perm_epochs.get(tenant_id, 0)
        if cur_ep == ep and snap is not None:
            runtime.auth_snapshots[tenant_id] = (ep, snap)
    return snap


def resolve_base_and_explicit_roles(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> set[str]:
    """计算操作员通过自身岗位、组织树继承以及管理员直接授予（不含他人委托）拥有的原生角色集合。"""
    snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    if snap is None:
        return set()
    return set(snap.native_roles.get(user_id, ()))


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
    *,
    runtime: GatewayRuntime | None = None,
) -> set[str]:
    """查询在指定时刻 at_ts 对受托人生效的临时借调角色（最多支持 MAX_DELEGATION_HOPS=2 跳，免疫环路）。"""
    snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    if snap is None:
        return set()
    return snap.resolve_active_delegated_roles(grantee_user_id, int(at_ts))


def _would_create_cycle(conn: sqlite3.Connection, tenant_id: str, grantor_uid: str, grantee_uid: str, role_name: str) -> bool:
    """在数据库当前 active 委托图上执行 BFS，检测新增 grantor -> grantee 是否会引入同角色有向环路。"""
    queue: deque[str] = deque([grantee_uid])
    visited: set[str] = {grantee_uid}
    while queue:
        curr = queue.popleft()
        rows = conn.execute(
            "SELECT grantee_user_id FROM delegation_grants "
            "WHERE tenant_id = ? AND grantor_user_id = ? AND delegated_role = ? AND active = 1",
            (tenant_id, curr, role_name),
        ).fetchall()
        for r in rows:
            nxt = str(r["grantee_user_id"])
            if nxt == grantor_uid:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """创建或撤销跨部门角色借调委托（校验跳数上限、禁止自委托与有向环路，立即递增 perm_epoch）。"""
    grantor_uid = require_strict_str(grantor_user_id, "grantor_user_id", max_len=128)
    grantee_uid = require_strict_str(grantee_user_id, "grantee_user_id", max_len=128)
    role = require_strict_str(delegated_role, "delegated_role", max_len=64)
    act = require_strict_str(action, "action", max_len=16).lower()

    if role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {role}")
    if actor_user_id != grantor_uid and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_uid == grantee_uid:
        raise ValueError("Cannot delegate role to self")
    if act not in ("create", "revoke"):
        raise ValueError("action must be 'create' or 'revoke'")

    if act == "create":
        s_at = require_strict_int(starts_at, "starts_at", min_val=0)
        e_at = require_strict_int(expires_at, "expires_at", min_val=1)
        if e_at <= s_at:
            raise ValueError("expires_at must be greater than starts_at")
    else:
        s_at = 0
        e_at = 0

    eval_ts = int(now_ts if now_ts is not None else time.time())

    def _apply(conn: sqlite3.Connection) -> int:
        u_check = conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE tenant_id = ? AND user_id IN (?, ?) AND active = 1",
            (tenant_id, grantor_uid, grantee_uid),
        ).fetchone()
        if not u_check or int(u_check["cnt"]) < 2:
            raise LookupError("Grantor or grantee not found in tenant")

        if act == "create":
            snap = _build_auth_snapshot(conn, tenant_id)
            if snap is None or not snap.is_user_active(grantor_uid) or not snap.is_user_active(grantee_uid):
                raise LookupError("Grantor or grantee not found in tenant")

            if _would_create_cycle(conn, tenant_id, grantor_uid, grantee_uid, role):
                raise ValueError("Delegation cycle is not allowed")

            grantor_native = snap.native_roles.get(grantor_uid, frozenset())
            can_delegate = role in grantor_native
            if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                can_delegate = snap.has_active_hop1_from_native(grantor_uid, role, eval_ts)
            if not can_delegate:
                raise PermissionError("Grantor does not possess delegatable role within hop limit")

            conn.execute(
                "INSERT INTO delegation_grants("
                "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (tenant_id, grantor_uid, grantee_uid, role, s_at, e_at, eval_ts),
            )
            return 1

        cur = conn.execute(
            "UPDATE delegation_grants SET active = 0 "
            "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
            (tenant_id, grantor_uid, grantee_uid, role),
        )
        return cur.rowcount

    if runtime is not None:
        with runtime.write_tx() as conn:
            affected = _apply(conn)
            runtime.bump_perm_epoch(tenant_id)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            affected = _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_uid,
        "grantee_user_id": grantee_uid,
        "delegated_role": role,
        "action": act,
        "affected": affected,
    }
