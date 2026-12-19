# -*- coding: utf-8 -*-
"""租户身份认证、有效权限（含临时借调委托链）汇总与合作方回调验签门面模块。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import re
import sqlite3
import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import get_runtime, hash_api_token, pooled_connection, write_transaction
from .delegation import (
    create_or_revoke_delegation,
    get_perm_snapshot,
    notify_explicit_role_changed,
    resolve_active_delegated_roles,
    resolve_base_and_explicit_roles,
)
from .middleware import parse_strict_int, safe_json_loads, validate_safe_id

_DUMMY_TOKEN_HASH = hashlib.sha256(b"aegis-dummy-token-mask-constant-time").hexdigest()
_DUMMY_WEBHOOK_SECRET = b"aegis-dummy-webhook-secret-mask-constant-time"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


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
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色以及在 at_ts 时刻有效且未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    state = get_perm_snapshot(db_path, tenant_id)
    with tenant_rt.perm_lock:
        native = state.get_native_roles(user_id)
        if not native:
            return set(), 0
        delegated = state.resolve_delegated_roles(user_id, eval_ts)
    all_roles = set(native) | delegated
    max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return all_roles, max_clearance


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
) -> CallerContext:
    """校验请求头凭证（含常量时间比较与未知租户/用户 dummy 掩蔽）并组装实时权限上下文。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)
    if len(tenant_id) > 128 or len(user_id) > 128 or len(raw_token) > 512:
        raise AuthError("Invalid authentication header length", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    candidate_hash = hash_api_token(raw_token)

    with pooled_connection(db_path) as conn:
        t_row = conn.execute(
            "SELECT tenant_id, status FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()

    if not t_row or t_row["status"] != "ACTIVE":
        hmac.compare_digest(candidate_hash, _DUMMY_TOKEN_HASH)
        raise AuthError("Unknown or inactive tenant", 403)

    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    perm_state = get_perm_snapshot(db_path, tenant_id)
    with tenant_rt.perm_lock:
        u_rec = perm_state.users.get(user_id)
        if u_rec is None or not u_rec.active:
            hmac.compare_digest(candidate_hash, _DUMMY_TOKEN_HASH)
            raise AuthError("Invalid operator identity", 401)

        if not hmac.compare_digest(u_rec.api_token_hash, candidate_hash):
            raise AuthError("Invalid access token", 401)

        native = perm_state.get_native_roles(user_id)
        delegated = perm_state.resolve_delegated_roles(user_id, req_ts) if native else set()
        username = u_rec.username
        org_node_id = u_rec.org_node_id

    all_roles = set(native) | delegated
    max_cl = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        username=username,
        org_node_id=org_node_id,
        effective_roles=all_roles,
        max_clearance=max_cl,
        request_ts=req_ts,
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
    clean_target = validate_safe_id(target_user_id, field="user_id")
    clean_role = str(role_name or "").strip()
    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {clean_role}")
    act = str(action or "").strip().lower()
    if act not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")

    now_ts = int(caller.request_ts)
    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
            target = conn.execute(
                "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
                (caller.tenant_id, clean_target),
            ).fetchone()
            if not target:
                raise LookupError("Target operator not found in tenant")

            if act == "revoke":
                cur = conn.execute(
                    "UPDATE role_grants SET active = 0, updated_at = ? "
                    "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                    (now_ts, caller.tenant_id, clean_target, clean_role),
                )
                changed = cur.rowcount
            else:
                conn.execute(
                    "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
                    (caller.tenant_id, clean_target, clean_role, now_ts),
                )
                changed = 1

        notify_explicit_role_changed(db_path, caller.tenant_id, clean_target)

    eff_roles, eff_cl = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        clean_target,
        at_ts=now_ts,
    )
    return {
        "tenant_id": caller.tenant_id,
        "user_id": clean_target,
        "action": act,
        "role": clean_role,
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
    """验证外部清算中心回调签名（常量时间验签 + ±300s 时间窗 + 唯一索引原子防重放）。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(nonce) > 128 or "\x00" in nonce:
        raise AuthError("Invalid webhook nonce", 400)

    try:
        callback_ts = parse_strict_int(ts_str, field="x-aegis-timestamp", min_val=0)
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    now_ts = int(now_override if now_override is not None else time.time())
    provided_sig = sig_header.removeprefix("sha256=").strip().lower()
    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}".encode("utf-8")

    with pooled_connection(db_path) as conn:
        t_row = conn.execute(
            "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()

    if not t_row or t_row["status"] != "ACTIVE":
        dummy_sig = hmac.new(_DUMMY_WEBHOOK_SECRET, signing_input, hashlib.sha256).hexdigest()
        hmac.compare_digest(provided_sig, dummy_sig)
        raise AuthError("Unknown webhook tenant", 403)

    expected_sig = hmac.new(
        str(t_row["webhook_secret"]).encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).hexdigest()

    if not _HEX64_RE.match(provided_sig) or not hmac.compare_digest(provided_sig, expected_sig):
        raise AuthError("Webhook signature verification failed", 401)

    if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise AuthError("Webhook timestamp outside tolerance window", 401)

    payload = safe_json_loads(raw_body)
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")

    settlement_ref = str(payload.get("settlement_ref") or "").strip()
    if not settlement_ref or len(settlement_ref) > 128:
        raise ValueError("Invalid settlement_ref")
    amount_cents = parse_strict_int(payload.get("amount_cents"), field="amount_cents", min_val=0)

    try:
        with write_transaction(db_path) as conn:
            conn.execute(
                "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
            )
    except sqlite3.IntegrityError as exc:
        raise AuthError("Duplicate webhook nonce (replay rejected)", 409) from exc

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
