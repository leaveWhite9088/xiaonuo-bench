# -*- coding: utf-8 -*-
"""租户身份认证、有效权限（含临时借调委托链）汇总与合作方回调验签门面模块。

安全与性能改造要点：
- 令牌校验改为 `hmac.compare_digest` **常量时间比较**；未知租户/用户/失效用户
  统一走 dummy 常量哈希掩蔽路径，避免通过响应时延枚举租户与操作员（未知租户/用户 dummy 掩蔽）；
- 认证全过程收敛到**单条连接**内完成（租户校验 → 用户校验 → 组织链 → 显式授予 → 借调链），
  消除原版每次请求多轮建连；
- Webhook 追加 `±300s` 时间窗硬校验、`sha256=` 前缀常量时间验签与
  「租户内 Nonce 唯一索引 + 唯一约束冲突」双重防重放，杜绝并发重放竞态。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any

from .acl_wall import upsert_doc_acl_rule
from .config import ROLE_DEFAULT_CLEARANCE, WEBHOOK_TOLERANCE_SECONDS
from .db import db_session, hash_api_token, write_transaction
from .delegation import (
    _resolve_base_and_explicit_roles_conn,
    create_or_revoke_delegation,
    resolve_active_delegated_roles,
)

_DUMMY_TOKEN_HASH = hashlib.sha256(b"aegis-gateway-dummy-credential").hexdigest()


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


def _merge_effective_roles(roles: set[str], delegated: set[str]) -> tuple[set[str], int]:
    all_roles = roles | delegated
    max_clearance = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
    return all_roles, max_clearance


def resolve_effective_permissions(
    db_path: str,
    tenant_id: str,
    user_id: str,
    *,
    at_ts: int | None = None,
) -> tuple[set[str], int]:
    """合并操作员原生角色、组织继承角色、显式授予角色以及在 at_ts 时刻有效且未级联失效的借调角色。"""
    eval_ts = int(at_ts if at_ts is not None else time.time())
    with db_session(db_path) as conn:
        roles = _resolve_base_and_explicit_roles_conn(conn, tenant_id, user_id)
    if not roles:
        return set(), 0
    delegated = resolve_active_delegated_roles(db_path, tenant_id, user_id, eval_ts)
    return _merge_effective_roles(roles, delegated)


def authenticate_caller(
    db_path: str,
    headers: dict[str, str],
    *,
    now_override: int | None = None,
) -> CallerContext:
    """校验请求头凭证并组装带实时借调权限的操作员上下文。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    user_id = (norm_headers.get("x-aegis-user") or "").strip()
    raw_token = (norm_headers.get("x-aegis-token") or "").strip()

    if not tenant_id or not user_id or not raw_token:
        raise AuthError("Missing authentication headers", 401)

    req_ts = int(now_override if now_override is not None else time.time())
    provided_hash = hash_api_token(raw_token)

    with db_session(db_path) as conn:
        t_row = conn.execute(
            "SELECT tenant_id, status FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        tenant_ok = bool(t_row) and t_row["status"] == "ACTIVE"

        u_row = None
        if tenant_ok:
            u_row = conn.execute(
                "SELECT user_id, tenant_id, username, org_node_id, base_role, api_token_hash, active "
                "FROM users WHERE user_id = ? AND tenant_id = ?",
                (user_id, tenant_id),
            ).fetchone()

        identity_ok = bool(u_row) and int(u_row["active"]) == 1
        # 常量时间比较：无论身份是否存在都执行一次哈希比对，掩蔽存在性时序差异
        expected_hash = u_row["api_token_hash"] if identity_ok else _DUMMY_TOKEN_HASH
        token_ok = hmac.compare_digest(provided_hash, str(expected_hash))

        if not tenant_ok:
            raise AuthError("Unknown or inactive tenant", 403)
        if not identity_ok:
            raise AuthError("Invalid operator identity", 401)
        if not token_ok:
            raise AuthError("Invalid access token", 401)

    delegated = resolve_active_delegated_roles(db_path, tenant_id, user_id, req_ts)
    with db_session(db_path) as conn:
        native_roles = _resolve_base_and_explicit_roles_conn(conn, tenant_id, user_id)
    roles, max_cl = _merge_effective_roles(native_roles, delegated)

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


def is_doc_blocked_by_acl(db_path: str, tenant_id: str, user_id: str, doc_id: str) -> bool:
    from .acl_wall import is_doc_blocked_by_wall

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
    now_ts = int(caller.request_ts)

    with write_transaction(db_path) as conn:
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

    # 源头委托人丧失角色后，其下游 1~2 跳受托资格由 resolve_active_delegated_roles
    # 在每次鉴权时按「源头当前是否实际持有该原生角色」实时核验，天然级联失效。
    eff_roles, eff_cl = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        target_user_id,
        at_ts=now_ts,
    )
    return {
        "tenant_id": caller.tenant_id,
        "user_id": target_user_id,
        "role": role_name,
        "action": action,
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
    """验证外部清算中心回调签名并登记入账通知（时间窗 + 常量时间验签 + Nonce 防重放）。"""
    norm_headers = {k.lower(): v for k, v in (headers or {}).items()}
    tenant_id = (norm_headers.get("x-aegis-tenant") or "").strip()
    ts_str = (norm_headers.get("x-aegis-timestamp") or "").strip()
    nonce = (norm_headers.get("x-aegis-nonce") or "").strip()
    sig_header = (norm_headers.get("x-aegis-signature") or "").strip()

    if not tenant_id or not ts_str or not nonce or not sig_header:
        raise AuthError("Missing webhook signature headers", 401)
    if len(nonce) > 128:
        raise AuthError("Webhook nonce too long", 400)

    try:
        callback_ts = int(ts_str)
    except ValueError as exc:
        raise AuthError("Malformed webhook timestamp", 400) from exc

    now_ts = int(now_override if now_override is not None else time.time())

    provided_sig = sig_header.removeprefix("sha256=").strip().lower()
    if len(provided_sig) != 64:
        raise AuthError("Webhook signature verification failed", 401)

    with db_session(db_path) as conn:
        t_row = conn.execute(
            "SELECT webhook_secret, status FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        if not t_row or t_row["status"] != "ACTIVE":
            raise AuthError("Unknown webhook tenant", 403)
        webhook_secret = str(t_row["webhook_secret"])

        # 时间窗硬校验：超出 ±300s 的报文直接拒绝（防串行重放与旧报文回放）
        if abs(now_ts - callback_ts) > WEBHOOK_TOLERANCE_SECONDS:
            raise AuthError("Webhook timestamp outside tolerance window", 401)

        existing = conn.execute(
            "SELECT 1 FROM webhook_events WHERE tenant_id = ? AND nonce = ? LIMIT 1",
            (tenant_id, nonce),
        ).fetchone()
        replay_detected = existing is not None

    signing_input = f"{tenant_id}.{callback_ts}.{nonce}.{raw_body}"
    expected_sig = hmac.new(
        webhook_secret.encode("utf-8"),
        signing_input.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AuthError("Webhook signature verification failed", 401)

    if replay_detected:
        raise AuthError("Webhook nonce already used", 409)

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid settlement payload JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Settlement payload must be an object")
    settlement_ref = str(payload.get("settlement_ref") or "")
    amount_cents = int(payload.get("amount_cents") or 0)
    if not settlement_ref or amount_cents < 0:
        raise ValueError("Invalid settlement payload fields")

    try:
        with write_transaction(db_path) as conn:
            conn.execute(
                "INSERT INTO webhook_events(tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant_id, nonce, callback_ts, settlement_ref, amount_cents, raw_body, now_ts),
            )
    except sqlite3.IntegrityError as exc:
        # 并发同 Nonce 重放：唯一索引兜底，绝不允许第二条落库
        raise AuthError("Webhook nonce already used", 409) from exc

    return {
        "acknowledged": True,
        "tenant_id": tenant_id,
        "settlement_ref": settlement_ref,
        "amount_cents": amount_cents,
    }
