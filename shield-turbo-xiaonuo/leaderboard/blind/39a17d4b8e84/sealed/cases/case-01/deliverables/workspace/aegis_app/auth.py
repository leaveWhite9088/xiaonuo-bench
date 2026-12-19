# -*- coding: utf-8 -*-
"""租户身份认证（常量时间防侧信道）、实时借调权限汇总与 Webhook 强防重放验签模块。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any, Callable

from .acl_wall import is_doc_blocked_by_wall, upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import hash_api_token, open_connection
from .delegation import (
    create_or_revoke_delegation,
    resolve_active_delegated_roles,
    resolve_base_and_explicit_roles,
)
from .validators import (
    MAX_JSON_DEPTH,
    MAX_REQUEST_BODY_BYTES,
    check_json_raw_limits,
    has_control_chars,
    parse_strict_int,
    parse_strict_str,
    reject_json_constant,
    validate_tenant_id_format,
)

_DUMMY_TOKEN_HASH = hash_api_token("aegis-dummy-constant-time-token-mask-v3").encode("utf-8")
_DUMMY_WEBHOOK_SECRET = b"aegis-dummy-constant-time-webhook-secret-v3"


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
    runtime: Any | None = None,
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色及在 at_ts 时刻有效未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    if runtime is not None:
        return runtime.get_perm_state(tenant_id).resolve_effective_permissions(user_id, eval_ts)

    roles = resolve_base_and_explicit_roles(db_path, tenant_id, user_id)
    if not roles:
        return set(), 0
    delegated = resolve_active_delegated_roles(db_path, tenant_id, user_id, eval_ts)
    all_roles = roles | delegated
    max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return all_roles, max_clearance


def _fetch_tenant_and_user(conn: Any, tenant_id: str, user_id: str) -> tuple[Any, Any]:
    t_row = conn.execute(
        "SELECT tenant_id, status FROM tenants WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchone()
    u_row = conn.execute(
        "SELECT user_id, tenant_id, username, org_node_id, base_role, api_token_hash, active "
        "FROM users WHERE user_id = ? AND tenant_id = ?",
        (user_id, tenant_id),
    ).fetchone()
    return t_row, u_row


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
    runtime: Any | None = None,
) -> CallerContext:
    """校验请求头凭证（未知租户/用户亦执行 dummy 常量时间哈希比对防时序侧信道）。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)
    if (
        len(tenant_id) > 128
        or len(user_id) > 128
        or len(raw_token) > 512
        or has_control_chars(tenant_id)
        or has_control_chars(user_id)
        or has_control_chars(raw_token)
    ):
        raise AuthError("Invalid authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    provided_hash_bytes = hash_api_token(raw_token).encode("utf-8")

    if runtime is not None:
        with runtime.read_conn() as conn:
            t_row, u_row = _fetch_tenant_and_user(conn, tenant_id, user_id)
    else:
        conn = open_connection(db_path, read_only=True)
        try:
            t_row, u_row = _fetch_tenant_and_user(conn, tenant_id, user_id)
        finally:
            conn.close()

    if not t_row or t_row["status"] != "ACTIVE":
        hmac.compare_digest(provided_hash_bytes, _DUMMY_TOKEN_HASH)
        raise AuthError("Unknown or inactive tenant", 403)

    if not u_row or not int(u_row["active"]):
        hmac.compare_digest(provided_hash_bytes, _DUMMY_TOKEN_HASH)
        raise AuthError("Invalid operator identity", 401)

    stored_hash_bytes = str(u_row["api_token_hash"]).encode("utf-8")
    if not hmac.compare_digest(provided_hash_bytes, stored_hash_bytes):
        raise AuthError("Invalid access token", 401)

    if not validate_tenant_id_format(tenant_id):
        raise AuthError("Invalid tenant identifier", 403)

    roles, max_cl = resolve_effective_permissions(
        db_path,
        tenant_id,
        user_id,
        at_ts=req_ts,
        runtime=runtime,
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


def require_admin(caller: CallerContext) -> None:
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise AuthError("COMPLIANCE_ADMIN role required", 403)


def is_doc_blocked_by_acl(
    db_path: str,
    tenant_id: str,
    user_id: str,
    doc_id: str,
    *,
    runtime: Any | None = None,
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
    runtime: Any | None = None,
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
        now_ts=caller.request_ts,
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
    runtime: Any | None = None,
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    clean_uid = parse_strict_str(target_user_id, "user_id", max_len=128)
    clean_role = parse_strict_str(role_name, "role", max_len=64)
    clean_action = parse_strict_str(action, "action", default="revoke", max_len=16)
    if clean_role not in ROLE_DEFAULT_CLEARANCE:
        raise ValueError(f"Unsupported role: {clean_role}")
    if clean_action not in ("grant", "revoke"):
        raise ValueError("action must be 'grant' or 'revoke'")
    now_ts = int(caller.request_ts)
    changed = 0

    def _apply(conn: Any) -> int:
        target = conn.execute(
            "SELECT user_id FROM users WHERE tenant_id = ? AND user_id = ?",
            (caller.tenant_id, clean_uid),
        ).fetchone()
        if not target:
            raise LookupError("Target operator not found in tenant")
        if clean_action == "revoke":
            cur = conn.execute(
                "UPDATE role_grants SET active = 0, updated_at = ? "
                "WHERE tenant_id = ? AND user_id = ? AND granted_role = ? AND active = 1",
                (now_ts, caller.tenant_id, clean_uid, clean_role),
            )
            return cur.rowcount
        conn.execute(
            "INSERT INTO role_grants(tenant_id, user_id, granted_role, active, updated_at) VALUES (?, ?, ?, 1, ?)",
            (caller.tenant_id, clean_uid, clean_role, now_ts),
        )
        return 1

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [lambda: runtime.invalidate_perm_state(caller.tenant_id)]
        with runtime.write_transaction(on_commit=callbacks) as conn:
            changed = _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            changed = _apply(conn)
            conn.commit()
        finally:
            conn.close()

    eff_roles, eff_cl = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        clean_uid,
        at_ts=now_ts,
        runtime=runtime,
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    """验证外部清算中心回调 HMAC-SHA256 签名（常量时间）、±300s 时间窗与并发原子 Nonce 防重放。"""
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if (
        len(tenant_id) > 128
        or len(nonce) > 128
        or len(sig_header) > 256
        or has_control_chars(tenant_id)
        or has_control_chars(nonce)
        or has_control_chars(sig_header)
    ):
        raise AuthError("Malformed webhook headers", 400)
    if not isinstance(raw_body, str) or len(raw_body) > MAX_REQUEST_BODY_BYTES:
        raise ValueError("Invalid webhook body")

    if not ts_str.isdigit():
        raise AuthError("Malformed webhook timestamp", 400)
    callback_ts = int(ts_str, 10)
    if callback_ts < 0 or callback_ts > (1 << 63) - 1:
        raise AuthError("Webhook timestamp out of range", 400)

    now_ts = int(now_override if now_override is not None else time.time())
    if runtime is not None:
        with runtime.read_conn() as rconn:
            t_row = rconn.execute(
                "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
    else:
        rconn = open_connection(db_path, read_only=True)
        try:
            t_row = rconn.execute(
                "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        finally:
            rconn.close()

    valid_tenant = bool(t_row and t_row["status"] == "ACTIVE" and t_row["webhook_secret"])
    secret_bytes = t_row["webhook_secret"].encode("utf-8") if valid_tenant else _DUMMY_WEBHOOK_SECRET
    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}".encode("utf-8")
    expected_sig_bytes = hmac.new(secret_bytes, signing_input, hashlib.sha256).hexdigest().encode("utf-8")
    provided_sig_bytes = sig_header.removeprefix("sha256=").strip().encode("utf-8")

    if not valid_tenant:
        hmac.compare_digest(provided_sig_bytes, expected_sig_bytes)
        raise AuthError("Unknown webhook tenant", 403)

    if not hmac.compare_digest(provided_sig_bytes, expected_sig_bytes):
        raise AuthError("Webhook signature verification failed", 401)

    if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise AuthError("Webhook timestamp outside tolerance window", 401)

    check_json_raw_limits(raw_body, max_depth=MAX_JSON_DEPTH)
    payload = json.loads(raw_body, parse_constant=reject_json_constant)
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object")
    settlement_ref = parse_strict_str(payload.get("settlement_ref"), "settlement_ref", max_len=128)
    amount_cents = parse_strict_int(payload.get("amount_cents", 0), "amount_cents", min_val=0)

    def _insert(conn: Any) -> None:
        dup = conn.execute(
            "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
            (tenant_id, nonce),
        ).fetchone()
        if dup:
            raise AuthError("Duplicate webhook nonce", 409)
        try:
            conn.execute(
                "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
            )
        except sqlite3.IntegrityError as exc:
            raise AuthError("Duplicate webhook nonce", 409) from exc

    if runtime is not None:
        with runtime.write_transaction() as conn:
            _insert(conn)
    else:
        wconn = open_connection(db_path, autocommit=True)
        try:
            wconn.execute("BEGIN IMMEDIATE")
            try:
                _insert(wconn)
                wconn.execute("COMMIT")
            except Exception:
                if wconn.in_transaction:
                    wconn.execute("ROLLBACK")
                raise
        finally:
            wconn.close()

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
