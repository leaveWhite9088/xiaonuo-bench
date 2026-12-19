# -*- coding: utf-8 -*-
"""跨部门角色临时借调委托（支持最多二级受控转借调）、防环路检测与有效期内级联资格核验模块。"""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from .config import MAX_DELEGATION_HOPS, ROLE_DEFAULT_CLEARANCE
from .middleware import parse_strict_int, parse_strict_str
from .state import EngineContext, TenantState, get_engine


class TenantAuthSnapshot:
    """租户级结构化认证与角色权限快照（由 auth_epoch 精确失效，委托窗口在请求时刻实时核验）。"""

    __slots__ = (
        "tenant_id",
        "tenant_status",
        "webhook_secret",
        "users",
        "org_lineage",
        "native_roles",
        "delegations_by_grantee",
        "delegations_by_grantor",
    )

    def __init__(
        self,
        tenant_id: str,
        tenant_status: str | None,
        webhook_secret: str | None,
        users: dict[str, tuple[str, str, str, str, int]],
        org_lineage: dict[str, tuple[str, ...]],
        native_roles: dict[str, frozenset[str]],
        delegations_by_grantee: dict[str, tuple[tuple[str, str, int, int], ...]],
        delegations_by_grantor: dict[str, tuple[tuple[str, str], ...]],
    ) -> None:
        self.tenant_id = tenant_id
        self.tenant_status = tenant_status
        self.webhook_secret = webhook_secret
        self.users = users
        self.org_lineage = org_lineage
        self.native_roles = native_roles
        self.delegations_by_grantee = delegations_by_grantee
        self.delegations_by_grantor = delegations_by_grantor


def _load_tenant_auth_snapshot_from_conn(conn: Any, tenant_id: str) -> TenantAuthSnapshot | None:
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
    parent_map: dict[str, str | None] = {}
    role_map: dict[str, str | None] = {}
    for r in org_rows:
        nid = str(r["node_id"])
        parent_map[nid] = str(r["parent_node_id"]) if r["parent_node_id"] else None
        role_map[nid] = str(r["inherited_role"]) if r["inherited_role"] else None

    # 预计算全组织树无环谱系链（由近及远：当前节点 -> 父节点 -> 根节点）与组织继承角色
    org_lineage: dict[str, tuple[str, ...]] = {}
    org_inherited: dict[str, frozenset[str]] = {}
    for nid in parent_map:
        chain: list[str] = []
        inh: set[str] = set()
        curr: str | None = nid
        visited: set[str] = set()
        while curr and curr not in visited:
            visited.add(curr)
            chain.append(curr)
            ir = role_map.get(curr)
            if ir:
                inh.add(ir)
            curr = parent_map.get(curr)
        org_lineage[nid] = tuple(chain)
        org_inherited[nid] = frozenset(inh)

    user_rows = conn.execute(
        "SELECT user_id, username, org_node_id, base_role, api_token_hash, active "
        "FROM users WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()
    users: dict[str, tuple[str, str, str, str, int]] = {}
    for r in user_rows:
        uid = str(r["user_id"])
        users[uid] = (
            str(r["username"]),
            str(r["org_node_id"]),
            str(r["base_role"]),
            str(r["api_token_hash"]),
            int(r["active"]),
        )

    grant_rows = conn.execute(
        "SELECT user_id, granted_role FROM role_grants WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    grants_by_user: dict[str, set[str]] = {}
    for r in grant_rows:
        grants_by_user.setdefault(str(r["user_id"]), set()).add(str(r["granted_role"]))

    native_roles: dict[str, frozenset[str]] = {}
    for uid, (_, node_id, base_role, _, active) in users.items():
        if active != 1:
            native_roles[uid] = frozenset()
            continue
        rset: set[str] = {base_role}
        inh = org_inherited.get(node_id)
        if inh:
            rset.update(inh)
        extra = grants_by_user.get(uid)
        if extra:
            rset.update(extra)
        native_roles[uid] = frozenset(rset)

    del_rows = conn.execute(
        "SELECT grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at "
        "FROM delegation_grants WHERE tenant_id = ? AND active = 1",
        (tenant_id,),
    ).fetchall()
    by_grantee_tmp: dict[str, list[tuple[str, str, int, int]]] = {}
    by_grantor_tmp: dict[str, list[tuple[str, str]]] = {}
    for r in del_rows:
        grantor = str(r["grantor_user_id"])
        grantee = str(r["grantee_user_id"])
        role = str(r["delegated_role"])
        s_ts = int(r["starts_at"])
        e_ts = int(r["expires_at"])
        by_grantee_tmp.setdefault(grantee, []).append((grantor, role, s_ts, e_ts))
        by_grantor_tmp.setdefault(grantor, []).append((grantee, role))

    return TenantAuthSnapshot(
        tenant_id=tenant_id,
        tenant_status=str(t_row["status"]),
        webhook_secret=str(t_row["webhook_secret"]),
        users=users,
        org_lineage=org_lineage,
        native_roles=native_roles,
        delegations_by_grantee={k: tuple(v) for k, v in by_grantee_tmp.items()},
        delegations_by_grantor={k: tuple(v) for k, v in by_grantor_tmp.items()},
    )


def get_auth_snapshot(
    db_path: str,
    tenant_id: str,
    *,
    engine: EngineContext | None = None,
) -> tuple[TenantAuthSnapshot | None, TenantState | None]:
    """安全获取租户认证快照：对不存在的伪造租户绝不分配常驻内存状态，防止内存放大 DoS。"""
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_existing_tenant(tenant_id)
    if tenant is not None:
        with tenant.auth_rwlock.read_lock():
            snap = tenant.auth_snapshot
            if snap is not None:
                return snap, tenant
        with tenant.auth_rwlock.write_lock():
            if tenant.auth_snapshot is None:
                with eng.pool.borrow() as conn:
                    tenant.auth_snapshot = _load_tenant_auth_snapshot_from_conn(conn, tenant_id)
            return tenant.auth_snapshot, tenant

    # 冷租户探测：先查库确认租户真实存在后再注册 TenantState
    with eng.pool.borrow() as conn:
        snap = _load_tenant_auth_snapshot_from_conn(conn, tenant_id)
    if snap is None:
        return None, None

    tenant = eng.get_tenant(tenant_id)
    with tenant.auth_rwlock.write_lock():
        if tenant.auth_snapshot is None:
            tenant.auth_snapshot = snap
        return tenant.auth_snapshot, tenant


def resolve_base_and_explicit_roles_from_snapshot(
    snap: TenantAuthSnapshot,
    user_id: str,
) -> set[str]:
    return set(snap.native_roles.get(user_id, ()))


def _has_valid_upstream_source(
    snap: TenantAuthSnapshot,
    grantee_user_id: str,
    role_name: str,
    at_ts: int,
    max_hops: int,
) -> bool:
    """在有向图上做带 visited 防环与跳数硬上限（<= MAX_DELEGATION_HOPS）的实时窗口 BFS 核验。"""
    if max_hops <= 0:
        return False
    grantee_info = snap.users.get(grantee_user_id)
    if not grantee_info or grantee_info[4] != 1:
        return False

    visited: set[str] = {grantee_user_id}
    queue: deque[tuple[str, int]] = deque([(grantee_user_id, 0)])
    by_grantee = snap.delegations_by_grantee
    users = snap.users
    native_roles = snap.native_roles

    while queue:
        curr, hop = queue.popleft()
        if hop >= max_hops:
            continue
        edges = by_grantee.get(curr)
        if not edges:
            continue
        next_hop = hop + 1
        for grantor, d_role, s_ts, e_ts in edges:
            if d_role != role_name:
                continue
            if not (s_ts <= at_ts < e_ts):
                continue
            if grantor in visited:
                continue
            u_info = users.get(grantor)
            if not u_info or u_info[4] != 1:
                continue
            if role_name in native_roles.get(grantor, ()):
                return True
            visited.add(grantor)
            if next_hop < max_hops:
                queue.append((grantor, next_hop))
    return False


def resolve_active_delegated_roles_from_snapshot(
    snap: TenantAuthSnapshot,
    grantee_user_id: str,
    at_ts: int,
) -> set[str]:
    """在指定时刻 at_ts 精确核验 1~2 跳有效且未级联失效的临时借调角色（防环路、零写自然过期降级）。"""
    grantee_info = snap.users.get(grantee_user_id)
    if not grantee_info or grantee_info[4] != 1:
        return set()
    edges = snap.delegations_by_grantee.get(grantee_user_id)
    if not edges:
        return set()

    candidate_roles = {
        d_role for _, d_role, s_ts, e_ts in edges if s_ts <= at_ts < e_ts
    }
    if not candidate_roles:
        return set()

    effective: set[str] = set()
    for role_name in candidate_roles:
        if _has_valid_upstream_source(snap, grantee_user_id, role_name, at_ts, MAX_DELEGATION_HOPS):
            effective.add(role_name)
    return effective


def resolve_base_and_explicit_roles(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    engine: EngineContext | None = None,
) -> set[str]:
    snap, _ = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is None:
        return set()
    return resolve_base_and_explicit_roles_from_snapshot(snap, user_id)


def resolve_active_delegated_roles(
    db_path: str,
    tenant_id: str,
    grantee_user_id: str,
    at_ts: int,
    *,
    engine: EngineContext | None = None,
) -> set[str]:
    snap, _ = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is None:
        return set()
    return resolve_active_delegated_roles_from_snapshot(snap, grantee_user_id, int(at_ts))


def _would_create_delegation_cycle(
    snap: TenantAuthSnapshot,
    grantor_user_id: str,
    grantee_user_id: str,
    delegated_role: str,
) -> bool:
    """检查新增 grantor -> grantee 是否在同角色的活跃委托图中构成任意长度的有向环。"""
    if grantor_user_id == grantee_user_id:
        return True
    visited: set[str] = {grantee_user_id}
    queue: deque[str] = deque([grantee_user_id])
    by_grantor = snap.delegations_by_grantor
    while queue:
        curr = queue.popleft()
        for nxt, role in by_grantor.get(curr, ()):
            if role != delegated_role:
                continue
            if nxt == grantor_user_id:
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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """创建或撤销跨部门角色借调委托（校验 2 跳深度上限并阻断任何有向委托环路）。"""
    grantor_uid = parse_strict_str(grantor_user_id, "grantor_user_id", max_len=128)
    grantee_uid = parse_strict_str(grantee_user_id, "grantee_user_id", max_len=128)
    role_name = parse_strict_str(delegated_role, "delegated_role", max_len=64)
    act = parse_strict_str(action, "action", max_len=16)

    if role_name not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported delegated_role: {role_name}")
    if actor_user_id != grantor_uid and "COMPLIANCE_ADMIN" not in actor_roles:
        raise PermissionError("Only grantor or COMPLIANCE_ADMIN may manage delegation")
    if grantor_uid == grantee_uid:
        raise ValueError("Cannot delegate role to self")
    if act not in ("create", "revoke"):
        raise ValueError("action must be 'create' or 'revoke'")

    if act == "create":
        s_ts = parse_strict_int(starts_at, "starts_at", min_val=0)
        e_ts = parse_strict_int(expires_at, "expires_at", min_val=1)
        if e_ts <= s_ts:
            raise ValueError("expires_at must be greater than starts_at")
    else:
        s_ts = 0
        e_ts = 0

    eval_ts = int(now_ts if now_ts is not None else time.time())
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)

    with tenant.auth_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                snap = _load_tenant_auth_snapshot_from_conn(conn, tenant_id)
                if snap is None:
                    raise LookupError("Tenant not found")
                g_src = snap.users.get(grantor_uid)
                g_dst = snap.users.get(grantee_uid)
                if not g_src or g_src[4] != 1 or not g_dst or g_dst[4] != 1:
                    raise LookupError("Grantor or grantee not found in tenant")

                if act == "create":
                    grantor_native = snap.native_roles.get(grantor_uid, frozenset())
                    can_delegate = role_name in grantor_native
                    if not can_delegate and MAX_DELEGATION_HOPS >= 2:
                        # 仅允许持有有效 1 跳上游原生来源的一级受托人发起二级转借调
                        can_delegate = _has_valid_upstream_source(
                            snap, grantor_uid, role_name, eval_ts, MAX_DELEGATION_HOPS - 1
                        )
                    if not can_delegate:
                        raise PermissionError("Grantor does not possess delegatable role within hop limit")
                    if _would_create_delegation_cycle(snap, grantor_uid, grantee_uid, role_name):
                        raise ValueError("Delegation would create a directed cycle")

                    conn.execute(
                        "INSERT INTO delegation_grants("
                        "tenant_id, grantor_user_id, grantee_user_id, delegated_role, starts_at, expires_at, active, created_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                        (tenant_id, grantor_uid, grantee_uid, role_name, s_ts, e_ts, eval_ts),
                    )
                    affected = 1
                else:
                    cur = conn.execute(
                        "UPDATE delegation_grants SET active = 0 "
                        "WHERE tenant_id = ? AND grantor_user_id = ? AND grantee_user_id = ? AND delegated_role = ? AND active = 1",
                        (tenant_id, grantor_uid, grantee_uid, role_name),
                    )
                    affected = cur.rowcount

                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        tenant.auth_snapshot = None
        tenant.auth_epoch += 1

    return {
        "tenant_id": tenant_id,
        "grantor_user_id": grantor_uid,
        "grantee_user_id": grantee_uid,
        "delegated_role": role_name,
        "action": act,
        "affected": affected,
    }
