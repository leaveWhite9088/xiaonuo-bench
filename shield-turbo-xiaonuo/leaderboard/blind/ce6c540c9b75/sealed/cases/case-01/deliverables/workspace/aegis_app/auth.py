# -*- coding: utf-8 -*-
"""租户身份认证、有效权限（含临时借调委托链）汇总与合作方回调验签门面模块。"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import db_conn, hash_api_token, immediate_transaction
from .delegation import (
    _collect_upstream_unlocked,
    _resolve_base_unlocked,
    _resolve_delegated_unlocked,
    create_or_revoke_delegation,
)
from .state import GatewayState, TenantRuntime, ephemeral_state
from .validators import parse_json_object_raw, strict_int

_DUMMY_TOKEN_HASH = hashlib.sha256(b"aegis-dummy-token-constant-time-mask").hexdigest()


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class CallerContext:
    tenant_id: str
    user_id: str
    username: str
    org_node_id: str
    effective_roles: set[str]
    max_clearance: int
    request_ts: int
    state: Any = field(default=None, repr=False, compare=False)


def _resolve_effective_unlocked(rt: TenantRuntime, user_id: str, eval_ts: int) -> tuple[set[str], int]:
    base_roles = _resolve_base_unlocked(rt, user_id)
    if not base_roles:
        return set(), 0
    delegated = _resolve_delegated_unlocked(rt, user_id, eval_ts)
    all_roles = base_roles | delegated
    max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return all_roles, max_clearance


def resolve_effective_permissions(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    at_ts: int | None = None,
    _state: GatewayState | None = None,
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色以及在 at_ts 时刻有效且未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    st = _state if isinstance(_state, GatewayState) else ephemeral_state(db_path)
    rt = st.runtime(tenant_id)
    rt.ensure_core()
    with rt.rwlock.read():
        return _resolve_effective_unlocked(rt, user_id, eval_ts)


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
    _state: GatewayState | None = None,
) -> CallerContext:
    """校验请求头凭证并组装带实时借调权限的操作员上下文（未知租户/用户常量时间掩蔽）。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    st = _state if isinstance(_state, GatewayState) else ephemeral_state(db_path)
    st.ensure_tenants()
    t_row = st.tenants.get(tenant_id)
    tenant_ok = bool(t_row and t_row.get("status") == "ACTIVE")

    provided_hash = hash_api_token(raw_token)
    expected_hash = _DUMMY_TOKEN_HASH
    user_row: dict[str, Any] | None = None
    rt: TenantRuntime | None = None
    if tenant_ok:
        rt = st.runtime(tenant_id)
        rt.ensure_core()
        with rt.rwlock.read():
            candidate = rt.users.get(user_id)
            if candidate and candidate["active"]:
                user_row = candidate
                expected_hash = candidate["api_token_hash"]

    token_ok = hmac.compare_digest(provided_hash, expected_hash)
    if not tenant_ok:
        raise AuthError("Unknown or inactive tenant", 403)
    if user_row is None:
        raise AuthError("Invalid operator identity", 401)
    if not token_ok:
        raise AuthError("Invalid access token", 401)

    assert rt is not None
    with rt.rwlock.read():
        roles, max_cl = _resolve_effective_unlocked(rt, user_id, req_ts)
        return CallerContext(
            tenant_id=tenant_id,
            user_id=user_id,
            username=user_row["username"],
            org_node_id=user_row["org_node_id"],
            effective_roles=roles,
            max_clearance=max_cl,
            request_ts=req_ts,
            state=st,
        )


def require_admin(caller: CallerContext) -> None:
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise AuthError("COMPLIANCE_ADMIN role required", 403)


def is_doc_blocked_by_acl(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    return is_doc_blocked_by_wall(db_path, tenant_id, user_id, doc_id)


def configure_doc_acl_rule(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
) -> dict[str, Any]:
    require_admin(caller)
    return upsert_doc_acl_rule(
        db_path,
        caller.tenant_id,
        doc_id=doc_id,
        subject_type=subject_type,
        subject_id=subject_id,
        effect=effect,
        active=active,
        _state=getattr(caller, "state", None),
    )


def manage_role_delegation(
    db_path: str,
    caller: CallerContext,
    *,
    grantor_user_id: str,
    grantee_user_id: str,
    delegated_role: str,
    starts_at: int,
    expires_at: int,
    action: str = "create",
) -> dict[str, Any]:
    try:
        return create_or_revoke_delegation(
            db_path,
            caller.tenant_id,
            caller.user_id,
            caller.effective_roles,
            grantor_user_id=grantor_user_id,
            grantee_user_id=grantee_user_id,
            delegated_role=delegated_role,
            starts_at=starts_at,
            expires_at=expires_at,
            action=action,
            now_ts=caller.request_ts,
            _state=getattr(caller, "state", None),
        )
    except PermissionError as exc:
        raise AuthError(str(exc), 403) from exc


def revoke_or_grant_role(
    db_path: str,
    caller: CallerContext,
    *,
    target_user_id: str,
    role_name: str,
    action: str,
) -> dict[str, Any]:
    require_admin(caller)
    if role_name not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {role_name}")
    now_ts = int(caller.request_ts)
    st = getattr(caller, "state", None)
    if not isinstance(st, GatewayState):
        st = ephemeral_state(db_path)
    rt = st.runtime(caller.tenant_id)
    rt.ensure_core()
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                target = conn.execute(
                    "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
                    (caller.tenant_id, target_user_id),
                ).fetchone()
                if not target:
                    raise LookupError("Target operator not found in tenant")
                if action == "revoke":
                    cur = conn.execute(
                        "UPDATE role_grants SET active = 0, updated_at = ? "
                        "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                        (now_ts, caller.tenant_id, target_user_id, role_name),
                    )
                    changed = cur.rowcount
                elif action == "grant":
                    conn.execute(
                        "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
                        (caller.tenant_id, target_user_id, role_name, now_ts),
                    )
                    changed = 1
                else:
                    raise ValueError("action must be 'grant' or 'revoke'")
        if action == "revoke":
            if changed > 0:
                grants = rt.user_grants.get(target_user_id)
                if grants is not None:
                    grants.discard(role_name)
                    if not grants:
                        rt.user_grants.pop(target_user_id, None)
        else:
            rt.user_grants.setdefault(target_user_id, set()).add(role_name)
        eff_roles, eff_cl = _resolve_effective_unlocked(rt, target_user_id, now_ts)

    return {
        "tenant_id": caller.tenant_id,
        "user_id": target_user_id,
        "action": action,
        "role": role_name,
        "updated_records": changed,
        "effective_clearance": eff_cl,
        "effective_roles": sorted(eff_roles),
    }


def process_settlement_webhook(
    db_path: str,
    headers: dict[str, str],
    raw_body: str,
    *,
    now_override: int | None = None,
) -> dict[str, Any]:
    """验证外部清算中心回调签名、时间窗与 Nonce 防重放并原子登记入账通知。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(ts_str) > 64:
        raise AuthError("Malformed webhook timestamp", 400)
    try:
        callback_ts = int(ts_str, 10)
    except (TypeError, ValueError) as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc
    if callback_ts < -(2**63) or callback_ts > 2**63 - 1:
        raise AuthError("Malformed webhook timestamp", 400)
    if len(nonce) > 256 or len(tenant_id) > 256:
        raise AuthError("Malformed webhook headers", 400)

    now_ts = int(now_override if now_override is not None else time.time())
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            t_row = conn.execute(
                "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
            if not t_row or t_row["status"] != "ACTIVE":
                raise AuthError("Unknown webhook tenant", 403)

            signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}"
            expected_sig = hmac.new(
                t_row["webhook_secret"].encode("utf-8"),
                signing_input.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

            provided_sig = sig_header.removeprefix("sha256=").strip()
            try:
                sig_ok = hmac.compare_digest(provided_sig, expected_sig)
            except TypeError:
                sig_ok = False
            if not sig_ok:
                raise AuthError("Webhook signature verification failed", 401)

            if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
                raise AuthError("Webhook timestamp outside allowed window", 401)

            if not isinstance(raw_body, str) or not raw_body.strip():
                raise ValueError("Invalid settlement payload")
            payload = parse_json_object_raw(raw_body)
            settlement_ref = str(payload.get("settlement_ref") or "").strip()
            if not settlement_ref or len(settlement_ref) > 256:
                raise ValueError("Invalid settlement payload fields")
            amount_raw = payload.get("amount_cents")
            if amount_raw is None:
                amount_cents = 0
            else:
                amount_cents = strict_int(amount_raw, "amount_cents", minimum=0)
            if amount_cents < 0:
                raise ValueError("Invalid settlement payload fields")

            replay = conn.execute(
                "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
                (tenant_id, nonce),
            ).fetchone()
            if replay:
                raise AuthError("Webhook nonce replay detected", 409)

            conn.execute(
                "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
            )
    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
