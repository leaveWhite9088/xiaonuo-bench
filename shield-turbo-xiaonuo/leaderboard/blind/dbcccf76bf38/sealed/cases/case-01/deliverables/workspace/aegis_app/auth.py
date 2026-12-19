# -*- coding: utf-8 -*-
"""租户身份认证（含未知实体常量时间掩蔽）、有效权限汇总与防重放回调验签模块。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import sqlite3
import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import hash_api_token
from .delegation import (
    create_or_revoke_delegation,
    get_auth_snapshot,
    resolve_active_delegated_roles_from_snapshot,
    resolve_base_and_explicit_roles_from_snapshot,
)
from .middleware import parse_json_payload, parse_strict_int, parse_strict_str
from .state import ConflictError, EngineContext, get_engine

_DUMMY_TOKEN_HASH = "0" * 64
_DUMMY_WEBHOOK_SECRET = b"aegis-dummy-constant-time-webhook-secret"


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
    engine: EngineContext | None = None,
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色以及在 at_ts 时刻有效的 1~2 跳借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    snap, tenant = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is None or tenant is None:
        return set(), 0

    with tenant.auth_rwlock.read_lock():
        roles = resolve_base_and_explicit_roles_from_snapshot(snap, user_id)
        if not roles:
            return set(), 0
        delegated = resolve_active_delegated_roles_from_snapshot(snap, user_id, eval_ts)
        all_roles = roles | delegated
        max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
        return all_roles, max_clearance


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
    engine: EngineContext | None = None,
) -> CallerContext:
    """校验请求头凭证并组装操作员上下文（未知租户/用户均执行 dummy 常量时间哈希掩蔽）。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)
    if len(tenant_id) > 64 or len(user_id) > 128 or len(raw_token) > 512:
        raise AuthError("Malformed authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    provided_hash = hash_api_token(raw_token)

    snap, tenant = get_auth_snapshot(db_path, tenant_id, engine=engine)
    if snap is None or tenant is None or snap.tenant_status != "ACTIVE":
        hmac.compare_digest(_DUMMY_TOKEN_HASH, provided_hash)
        raise AuthError("Unknown or inactive tenant", 403)

    with tenant.auth_rwlock.read_lock():
        u_info = snap.users.get(user_id)
        if not u_info or u_info[4] != 1:
            hmac.compare_digest(_DUMMY_TOKEN_HASH, provided_hash)
            raise AuthError("Invalid operator identity", 401)

        username, org_node_id, _, stored_hash, _ = u_info
        if not hmac.compare_digest(stored_hash, provided_hash):
            raise AuthError("Invalid access token", 401)

        base_roles = resolve_base_and_explicit_roles_from_snapshot(snap, user_id)
        delegated = resolve_active_delegated_roles_from_snapshot(snap, user_id, req_ts)
        all_roles = base_roles | delegated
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


def is_doc_blocked_by_acl(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    engine: EngineContext | None = None,
) -> bool:
    return is_doc_blocked_by_wall(db_path, tenant_id, user_id, doc_id, engine=engine)


def configure_doc_acl_rule(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
    engine: EngineContext | None = None,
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
        engine=engine,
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
    engine: EngineContext | None = None,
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
            engine=engine,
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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    target_uid = parse_strict_str(target_user_id, "user_id", max_len=128)
    r_name = parse_strict_str(role_name, "role", max_len=64)
    act = parse_strict_str(action, "action", max_len=16)

    if r_name not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {r_name}")
    if act not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")

    now_ts = int(caller.request_ts)
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.auth_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                target = conn.execute(
                    "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
                    (caller.tenant_id, target_uid),
                ).fetchone()
                if not target:
                    raise LookupError("Target operator not found in tenant")

                if act == "revoke":
                    cur = conn.execute(
                        "UPDATE role_grants SET active = 0, updated_at = ? "
                        "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                        (now_ts, caller.tenant_id, target_uid, r_name),
                    )
                    changed = cur.rowcount
                else:
                    conn.execute(
                        "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) "
                        "VALUES (?, ?, ?, 1, ?)",
                        (caller.tenant_id, target_uid, r_name, now_ts),
                    )
                    changed = 1
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        # 立即失效认证快照并递增 auth_epoch，使下游 1~2 跳借调受托人同步级联失效
        tenant.auth_snapshot = None
        tenant.auth_epoch += 1

    eff_roles, eff_cl = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        target_uid,
        at_ts=now_ts,
        engine=eng,
    )
    return {
        "tenant_id": caller.tenant_id,
        "user_id": target_uid,
        "action": act,
        "role": r_name,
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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """验证外部清算中心回调签名（常量时间比较、±300s 时间窗与并发/串行 Nonce 唯一防重放）。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(tenant_id) > 64 or len(nonce) > 128 or len(sig_header) > 128:
        raise AuthError("Malformed webhook headers", 400)

    try:
        callback_ts = parse_strict_int(ts_str, "X-Aegis-Timestamp", min_val=0, allow_str=True)
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    provided_sig = sig_header.removeprefix("sha256=").strip()
    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}"
    signing_bytes = signing_input.encode("utf-8")

    eng = engine if engine is not None else get_engine(db_path)
    snap, tenant = get_auth_snapshot(db_path, tenant_id, engine=eng)
    if snap is None or tenant is None or snap.tenant_status != "ACTIVE" or not snap.webhook_secret:
        dummy_sig = hmac.new(_DUMMY_WEBHOOK_SECRET, signing_bytes, hashlib.sha256).hexdigest()
        hmac.compare_digest(provided_sig, dummy_sig)
        raise AuthError("Unknown webhook tenant", 403)

    expected_sig = hmac.new(
        snap.webhook_secret.encode("utf-8"),
        signing_bytes,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AuthError("Webhook signature verification failed", 401)

    now_ts = int(now_override if now_override is not None else time.time())
    if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise AuthError("Webhook timestamp outside allowed tolerance window", 401)

    # 验签通过后再对载荷执行深度受控的 JSON 解析与严格类型校验
    payload, _ = parse_json_payload(raw_body)
    settlement_ref = parse_strict_str(payload.get("settlement_ref"), "settlement_ref", max_len=128)
    amount_cents = parse_strict_int(payload.get("amount_cents"), "amount_cents", min_val=0, default=0)

    with tenant.webhook_lock:
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                dup = conn.execute(
                    "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
                    (tenant_id, nonce),
                ).fetchone()
                if dup:
                    raise ConflictError("Duplicate webhook nonce (replay rejected)")
                conn.execute(
                    "INSERT INTO webhook_events("
                    "tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise ConflictError("Duplicate webhook nonce (replay rejected)") from exc
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
