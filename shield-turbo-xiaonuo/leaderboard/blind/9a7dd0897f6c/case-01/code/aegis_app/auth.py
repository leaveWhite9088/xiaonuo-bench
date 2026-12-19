# -*- coding: utf-8 -*-
"""租户身份认证（常量时间掩蔽防枚举）、有效权限汇总与合作方回调防重放验签门面模块。"""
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
from .db import GatewayRuntime, hash_api_token, open_connection
from .delegation import (
    create_or_revoke_delegation,
    get_auth_snapshot,
)
from .middleware import (
    ConflictError,
    require_strict_int,
    require_strict_str,
    safe_json_loads,
)

_DUMMY_TOKEN_HASH = hash_api_token("aegis-dummy-constant-time-mask-token")
_DUMMY_WEBHOOK_SECRET = "aegis-dummy-webhook-secret-constant-time-mask"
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


def _clean_header(norm_headers: dict[str, str], name: str, *, max_len: int = 512) -> str:
    val = norm_headers.get(name)
    if val is None:
        return ""
    if not isinstance(val, str):
        raise AuthError("Malformed authentication header", 400)
    if "\x00" in val or "\r" in val or "\n" in val or len(val) > max_len:
        raise AuthError("Malformed authentication header", 400)
    return val.strip()


def resolve_effective_permissions(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    at_ts: int | None = None,
    runtime: GatewayRuntime | None = None,
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色以及在 at_ts 时刻有效且未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    if snap is None:
        return set(), 0
    return snap.resolve_effective_permissions(user_id, eval_ts)


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
    runtime: GatewayRuntime | None = None,
) -> CallerContext:
    """校验请求头凭证（未知租户/用户均执行 dummy SHA-256 + compare_digest 常量时间掩蔽）。"""
    norm_headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    tenant_id = _clean_header(norm_headers, "x-aegis-tenant", max_len=128)
    user_id = _clean_header(norm_headers, "x-aegis-user", max_len=128)
    raw_token = _clean_header(norm_headers, "x-aegis-token", max_len=512)

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    provided_hash = hash_api_token(raw_token)

    snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    tenant_ok = snap is not None and snap.tenant_status == "ACTIVE"
    u_info = snap.users.get(user_id) if (tenant_ok and snap is not None) else None
    user_ok = u_info is not None and u_info[0] == 1
    expected_hash = u_info[3] if (user_ok and u_info is not None) else _DUMMY_TOKEN_HASH
    token_ok = hmac.compare_digest(expected_hash, provided_hash)

    if not tenant_ok or snap is None:
        raise AuthError("Unknown or inactive tenant", 403)
    if not user_ok or u_info is None:
        raise AuthError("Invalid operator identity", 401)
    if not token_ok:
        raise AuthError("Invalid access token", 401)

    roles, max_cl = snap.resolve_effective_permissions(user_id, req_ts)
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        username=u_info[4],
        org_node_id=u_info[1],
        effective_roles=roles,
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
    runtime: GatewayRuntime | None = None,
) -> bool:
    return is_doc_blocked_by_wall(db_path, tenant_id, user_id, doc_id, runtime=runtime)


def configure_doc_acl_rule(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    subject_type: str,
    subject_id: str,
    effect: str = "DENY",
    active: bool = True,
    runtime: GatewayRuntime | None = None,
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
        runtime=runtime,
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
    runtime: GatewayRuntime | None = None,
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
            runtime=runtime,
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    clean_target = require_strict_str(target_user_id, "user_id", max_len=128)
    clean_role = require_strict_str(role_name, "role", max_len=64)
    clean_action = require_strict_str(action, "action", max_len=16).lower()

    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {clean_role}")
    if clean_action not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")
    now_ts = int(caller.request_ts)

    def _apply(conn: sqlite3.Connection) -> int:
        target = conn.execute(
            "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
            (caller.tenant_id, clean_target),
        ).fetchone()
        if not target:
            raise LookupError("Target operator not found in tenant")

        if clean_action == "revoke":
            cur = conn.execute(
                "UPDATE role_grants SET active = 0, updated_at = ? "
                "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                (now_ts, caller.tenant_id, clean_target, clean_role),
            )
            return cur.rowcount
        conn.execute(
            "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
            (caller.tenant_id, clean_target, clean_role, now_ts),
        )
        return 1

    if runtime is not None:
        with runtime.write_tx() as conn:
            changed = _apply(conn)
            # 仅递增 perm_epoch，级联失效该用户下游 1~2 跳借调授权，不清空文档与 ACL 缓存
            runtime.bump_perm_epoch(caller.tenant_id)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            changed = _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    eff_roles, eff_cl = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        clean_target,
        at_ts=now_ts,
        runtime=runtime,
    )
    return {
        "tenant_id": caller.tenant_id,
        "user_id": clean_target,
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """验证外部清算中心回调 HMAC 签名（常量时间）、±300s 时间窗及并发 Nonce 唯一性防重放。"""
    norm_headers = {str(k).lower(): v for k, v in (headers or {}).items()}
    tenant_id = _clean_header(norm_headers, "x-aegis-tenant", max_len=128)
    ts_str = _clean_header(norm_headers, "x-aegis-timestamp", max_len=32)
    nonce = _clean_header(norm_headers, "x-aegis-nonce", max_len=128)
    sig_header = _clean_header(norm_headers, "x-aegis-signature", max_len=256)

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)

    try:
        callback_ts = require_strict_int(ts_str, "X-Aegis-Timestamp", min_val=0, allow_str=True)
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    now_ts = int(now_override if now_override is not None else time.time())
    snap = get_auth_snapshot(db_path, tenant_id, runtime=runtime)
    tenant_ok = snap is not None and snap.tenant_status == "ACTIVE"
    secret = snap.webhook_secret if (tenant_ok and snap is not None) else _DUMMY_WEBHOOK_SECRET

    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}"
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    provided_sig = sig_header
    if provided_sig.lower().startswith("sha256="):
        provided_sig = provided_sig[7:].strip()
    provided_norm = provided_sig.lower()
    format_ok = bool(_HEX64_RE.fullmatch(provided_norm))
    sig_ok = hmac.compare_digest(provided_norm if format_ok else ("0" * 64), expected_sig)

    if not tenant_ok:
        raise AuthError("Unknown webhook tenant", 403)
    if not format_ok or not sig_ok:
        raise AuthError("Webhook signature verification failed", 401)
    if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise AuthError("Webhook timestamp outside tolerance window", 401)

    payload = safe_json_loads(raw_body) if raw_body.strip() else {}
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")
    settlement_ref = require_strict_str(payload.get("settlement_ref"), "settlement_ref", max_len=128)
    raw_amt = payload.get("amount_cents")
    if raw_amt is None:
        amount_cents = 0
    else:
        amount_cents = require_strict_int(raw_amt, "amount_cents", min_val=0)

    def _insert_event(conn: sqlite3.Connection) -> None:
        dup = conn.execute(
            "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
            (tenant_id, nonce),
        ).fetchone()
        if dup is not None:
            raise ConflictError("Duplicate webhook nonce (replay detected)")
        try:
            conn.execute(
                "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("Duplicate webhook nonce (replay detected)") from exc

    if runtime is not None:
        with runtime.write_tx() as conn:
            _insert_event(conn)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _insert_event(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
