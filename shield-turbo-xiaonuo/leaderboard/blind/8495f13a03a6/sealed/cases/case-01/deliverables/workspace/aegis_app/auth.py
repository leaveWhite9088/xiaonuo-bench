# -*- coding: utf-8 -*-
"""租户身份认证、有效权限（含临时借调委托链）汇总与合作方回调验签门面模块。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import hash_api_token, open_connection, write_txn
from .middleware import _check_json_depth, strict_int
from .delegation import (
    create_or_revoke_delegation,
    resolve_active_delegated_roles,
    resolve_base_and_explicit_roles,
)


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


def resolve_effective_permissions(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    at_ts: int | None = None,
    conn=None,
) -> tuple[set[str], int]:
    """合并原生/组织继承/显式授予角色与 at_ts 时刻有效且未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        roles = resolve_base_and_explicit_roles(db_path, tenant_id, user_id, conn=conn)
        if not roles:
            return set(), 0
        delegated = resolve_active_delegated_roles(db_path, tenant_id, user_id, eval_ts, conn=conn)
        all_roles = roles | delegated
        max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
        return all_roles, max_clearance
    finally:
        if own:
            conn.close()


_DUMMY_HASH = hash_api_token("aegis-dummy-token-for-constant-time")


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
) -> CallerContext:
    """校验请求头凭证（统一 401 文案 + 常量时间比较，杜绝租户/用户枚举）。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)
    if len(tenant_id) > 128 or len(user_id) > 128 or len(raw_token) > 512:
        raise AuthError("Authentication failed", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    conn = open_connection(db_path)
    try:
        u_row = conn.execute(
            "SELECT u.user_id, u.username, u.org_node_id, u.api_token_hash, u.active, t.status AS t_status "
            "FROM users u LEFT JOIN tenants t ON t.tenant_id = u.tenant_id "
            "WHERE u.user_id = ? AND u.tenant_id = ?",
            (user_id, tenant_id),
        ).fetchone()
        stored = u_row["api_token_hash"] if u_row else _DUMMY_HASH
        token_ok = hmac.compare_digest(str(stored), hash_api_token(raw_token))
        if not u_row or not u_row["active"] or not token_ok:
            raise AuthError("Authentication failed", 401)
        if u_row["t_status"] != "ACTIVE":
            raise AuthError("Unknown or inactive tenant", 403)

        roles, max_cl = resolve_effective_permissions(
            db_path, tenant_id, user_id, at_ts=req_ts, conn=conn
        )
        return CallerContext(
            tenant_id=tenant_id,
            user_id=user_id,
            username=u_row["username"],
            org_node_id=u_row["org_node_id"],
            effective_roles=roles,
            max_clearance=max_cl,
            request_ts=req_ts,
        )
    finally:
        conn.close()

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
    if action not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")
    now_ts = int(caller.request_ts)
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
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
            else:
                conn.execute(
                    "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
                    (caller.tenant_id, target_user_id, role_name, now_ts),
                )
                changed = 1
        eff_roles, eff_cl = resolve_effective_permissions(
            db_path, caller.tenant_id, target_user_id, at_ts=now_ts, conn=conn
        )
    finally:
        conn.close()
    return {
        "tenant_id": caller.tenant_id,
        "user_id": target_user_id,
        "action": action,
        "role": role_name,
        "updated_records": changed,
        "effective_clearance": eff_cl,
        "effective_roles": sorted(eff_roles),
    }


_DUMMY_SECRET = "whsec_dummy_constant_time_mask_value"
_REPLAY_CONFLICT = "Webhook nonce replay detected"


def process_settlement_webhook(
    db_path: str,
    headers: dict[str, str],
    raw_body: str,
    *,
    now_override: int | None = None,
) -> dict[str, Any]:
    """验证清算回调：常量时间验签 + ±300s 时间窗 + 事务内原子 Nonce 防重放。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(tenant_id) > 128 or len(nonce) > 128 or len(sig_header) > 256:
        raise AuthError("Webhook authentication failed", 401)
    try:
        callback_ts = strict_int(ts_str, "timestamp")
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    conn = open_connection(db_path)
    try:
        t_row = conn.execute(
            "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        known = bool(t_row) and t_row["status"] == "ACTIVE"
        secret = t_row["webhook_secret"] if known else _DUMMY_SECRET

        signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}"
        expected_sig = hmac.new(
            secret.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        provided_sig = sig_header.removeprefix("sha256=").strip()
        sig_ok = hmac.compare_digest(provided_sig.encode("utf-8"), expected_sig.encode("utf-8"))
        if not known or not sig_ok:
            raise AuthError("Webhook authentication failed", 401)

        now_ts = int(now_override if now_override is not None else time.time())
        if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
            raise AuthError("Webhook timestamp outside tolerance window", 401)

        _check_json_depth(raw_body)
        payload = json.loads(raw_body)
        if not isinstance(payload, dict):
            raise ValueError("Invalid settlement payload fields")
        settlement_ref = payload.get("settlement_ref")
        if not isinstance(settlement_ref, str) or not settlement_ref or len(settlement_ref) > 256:
            raise ValueError("Invalid settlement payload fields")
        amount_cents = strict_int(payload.get("amount_cents") or 0, "amount_cents", lo=0)

        with write_txn(conn):
            dup = conn.execute(
                "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
                (tenant_id, nonce),
            ).fetchone()
            if dup:
                raise AuthError(_REPLAY_CONFLICT, 409)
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
    finally:
        conn.close()