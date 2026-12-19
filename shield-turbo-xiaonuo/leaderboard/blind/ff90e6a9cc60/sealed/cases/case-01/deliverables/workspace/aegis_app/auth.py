# -*- coding: utf-8 -*-
"""租户身份认证、有效权限（含临时借调委托链）汇总与合作方回调验签门面模块。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import pathlib
import sqlite3
import time
from typing import Any

from ._runtime import (
    REGISTRY,
    precheck_json_complexity,
    require_clean_str,
    require_strict_int,
)
from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import borrow_connection, hash_api_token
from .delegation import (
    create_or_revoke_delegation,
    get_tenant_auth_snapshot,
    resolve_active_delegated_roles,
    resolve_base_and_explicit_roles,
)

_DUMMY_TOKEN_HASH = hashlib.sha256(b"AEGIS_DUMMY_CONSTANT_TIME_MASK_TOKEN").hexdigest()
_DUMMY_WEBHOOK_SECRET = b"whsec_dummy_constant_time_mask_secret_0000"


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(slots=True)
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
    roles = resolve_base_and_explicit_roles(db_path, tenant_id, user_id)
    if not roles:
        return set(), 0

    delegated = resolve_active_delegated_roles(db_path, tenant_id, user_id, eval_ts)
    all_roles = roles | delegated
    max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return all_roles, max_clearance


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
) -> CallerContext:
    """校验请求头凭证并组装带实时借调权限的操作员上下文（未知租户/用户执行 dummy 常量时间哈希掩蔽）。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)
    if len(tenant_id) > 128 or len(user_id) > 128 or len(raw_token) > 512:
        raise AuthError("Malformed authentication headers", 401)
    if "\x00" in tenant_id or "\x00" in user_id or "\x00" in raw_token:
        raise AuthError("Malformed authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    provided_hash = hash_api_token(raw_token)
    snap = get_tenant_auth_snapshot(db_path, tenant_id)

    if snap is None or snap.tenant_status != "ACTIVE":
        hmac.compare_digest(provided_hash, _DUMMY_TOKEN_HASH)
        raise AuthError("Unknown or inactive tenant", 403)

    u_info = snap.users.get(user_id)
    if u_info is None or u_info[2] != 1:
        hmac.compare_digest(provided_hash, _DUMMY_TOKEN_HASH)
        raise AuthError("Invalid operator identity", 401)

    org_node_id, _, _, username, stored_hash = u_info
    if not hmac.compare_digest(stored_hash, provided_hash):
        raise AuthError("Invalid access token", 401)

    roles, max_cl = resolve_effective_permissions(
        db_path,
        tenant_id,
        user_id,
        at_ts=req_ts,
    )
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        username=username,
        org_node_id=org_node_id,
        effective_roles=roles,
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
    clean_uid = require_clean_str(target_user_id, "user_id")
    clean_role = require_clean_str(role_name, "role")
    clean_action = require_clean_str(action, "action")

    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {clean_role}")
    now_ts = int(caller.request_ts)
    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            target = conn.execute(
                "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
                (caller.tenant_id, clean_uid),
            ).fetchone()
            if not target:
                raise LookupError("Target operator not found in tenant")

            conn.execute("BEGIN IMMEDIATE")
            if clean_action == "revoke":
                cur = conn.execute(
                    "UPDATE role_grants SET active = 0, updated_at = ? "
                    "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                    (now_ts, caller.tenant_id, clean_uid, clean_role),
                )
                changed = cur.rowcount
            elif clean_action == "grant":
                conn.execute(
                    "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
                    (caller.tenant_id, clean_uid, clean_role, now_ts),
                )
                changed = 1
            else:
                conn.execute("ROLLBACK")
                raise ValueError("action must be 'grant' or 'revoke'")
            conn.execute("COMMIT")

        REGISTRY.bump_auth_epoch(norm_db, caller.tenant_id)

    eff_roles, eff_cl = resolve_effective_permissions(
        norm_db,
        caller.tenant_id,
        clean_uid,
        at_ts=now_ts,
    )
    return {
        "tenant_id": caller.tenant_id,
        "user_id": clean_uid,
        "action": clean_action,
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
    """验证外部清算中心回调签名、±300s 时间窗并拦截并发/串行重复 Nonce 重放。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(tenant_id) > 128 or len(nonce) > 256 or len(sig_header) > 256:
        raise AuthError("Malformed webhook headers", 400)
    if "\x00" in tenant_id or "\x00" in nonce or "\x00" in sig_header:
        raise AuthError("Malformed webhook headers", 400)

    try:
        callback_ts = require_strict_int(ts_str, "timestamp")
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    now_ts = int(now_override if now_override is not None else time.time())

    snap = get_tenant_auth_snapshot(db_path, tenant_id)
    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}".encode("utf-8")

    if snap is None or snap.tenant_status != "ACTIVE":
        dummy_sig = hmac.new(_DUMMY_WEBHOOK_SECRET, signing_input, hashlib.sha256).hexdigest()
        hmac.compare_digest(sig_header.removeprefix("sha256=").strip(), dummy_sig)
        raise AuthError("Unknown webhook tenant", 403)

    expected_sig = hmac.new(
        snap.webhook_secret.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).hexdigest()

    provided_sig = sig_header.removeprefix("sha256=").strip()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AuthError("Webhook signature verification failed", 401)

    if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise AuthError("Webhook timestamp outside tolerance window", 401)

    precheck_json_complexity(raw_body)
    payload = json.loads(raw_body)
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")

    settlement_ref = require_clean_str(payload.get("settlement_ref"), "settlement_ref", max_len=128)
    amount_cents = require_strict_int(payload.get("amount_cents", 0), "amount_cents", min_val=0)

    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
                (tenant_id, nonce),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                raise AuthError("Duplicate webhook nonce replay rejected", 409)
            try:
                conn.execute(
                    "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise AuthError("Duplicate webhook nonce replay rejected", 409) from exc

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
