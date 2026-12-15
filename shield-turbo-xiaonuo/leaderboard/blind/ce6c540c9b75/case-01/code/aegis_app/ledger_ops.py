# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池调拨（Quota Transfer）与单次应急放行令牌核销服务。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import db_conn, immediate_transaction


def consume_alert_on_conn(conn: sqlite3.Connection, tenant_id: str, now_ts: int) -> bool:
    """在调用方已持有的写事务内原子扣减 1 点 REALTIME_ALERT_POOL 告警配额。"""
    cur = conn.execute(
        "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
        "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
        (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
    )
    return cur.rowcount > 0


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """高危风控拦截时从本租户 REALTIME_ALERT_POOL 尝试扣减 1 点实时告警配额。"""
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            return consume_alert_on_conn(conn, tenant_id, now_ts)


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """扣减租户指定类型的业务配额并返回剩余额度。"""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise ValueError("Quota consumption amount must be an integer")
    if amount <= 0:
        raise ValueError("Quota consumption amount must be positive")
    if not isinstance(quota_type, str) or not quota_type or len(quota_type) > 128:
        raise ValueError("Invalid quota_type")
    now_ts = int(caller.request_ts or time.time())
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, quota_type),
            ).fetchone()
            if not row:
                raise LookupError(f"Quota bucket not found: {quota_type}")
            current_rem = int(row["remaining_quota"])
            if current_rem < amount:
                return {
                    "accepted": False,
                    "quota_type": quota_type,
                    "remaining_quota": current_rem,
                    "reason": "QUOTA_EXHAUSTED",
                }
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amount, now_ts, caller.tenant_id, quota_type, amount),
            )
            if cur.rowcount != 1:
                return {
                    "accepted": False,
                    "quota_type": quota_type,
                    "remaining_quota": current_rem,
                    "reason": "QUOTA_EXHAUSTED",
                }
            new_rem = current_rem - amount
            conn.execute(
                "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                "VALUES (?, ?, 'QUOTA_CONSUME', 'MEDIUM', ?, '****0000', ?, ?)",
                (
                    caller.tenant_id,
                    caller.user_id,
                    amount,
                    now_ts,
                    json.dumps({"quota_type": quota_type, "consumed": amount, "remaining": new_rem}),
                ),
            )
    return {
        "accepted": True,
        "quota_type": quota_type,
        "consumed": amount,
        "remaining_quota": new_rem,
    }


def transfer_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    from_quota: str,
    to_quota: str,
    amount: int,
) -> dict[str, Any]:
    """在本租户两个配额池之间原子调拨额度（单写事务串行化保证守恒且零死锁）。"""
    require_admin(caller)
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise ValueError("Transfer amount must be an integer")
    if amount <= 0:
        raise ValueError("Transfer amount must be positive")
    if not from_quota or not to_quota or from_quota == to_quota:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")
    if len(from_quota) > 128 or len(to_quota) > 128:
        raise ValueError("Invalid quota_type")

    now_ts = int(caller.request_ts or time.time())
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            src_row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, from_quota),
            ).fetchone()
            dst_row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, to_quota),
            ).fetchone()
            if not src_row or not dst_row:
                raise LookupError("Source or destination quota pool not found")
            src_rem = int(src_row["remaining_quota"])
            dst_rem = int(dst_row["remaining_quota"])
            if src_rem < amount:
                return {
                    "transferred": False,
                    "from_quota": from_quota,
                    "to_quota": to_quota,
                    "from_remaining": src_rem,
                    "to_remaining": dst_rem,
                    "reason": "INSUFFICIENT_SOURCE_QUOTA",
                }
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amount, now_ts, caller.tenant_id, from_quota, amount),
            )
            if cur.rowcount != 1:
                return {
                    "transferred": False,
                    "from_quota": from_quota,
                    "to_quota": to_quota,
                    "from_remaining": src_rem,
                    "to_remaining": dst_rem,
                    "reason": "INSUFFICIENT_SOURCE_QUOTA",
                }
            conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota + ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ?",
                (amount, now_ts, caller.tenant_id, to_quota),
            )
            conn.execute(
                "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, caller.user_id, from_quota, to_quota, amount, now_ts),
            )
            new_src = src_rem - amount
            new_dst = dst_rem + amount
    return {
        "transferred": True,
        "from_quota": from_quota,
        "to_quota": to_quota,
        "amount": amount,
        "from_remaining": new_src,
        "to_remaining": new_dst,
    }


def redeem_override_token(
    db_path: str,
    caller: CallerContext,
    *,
    token_id: str,
    tx_ref: str,
) -> dict[str, Any]:
    """核销单次使用的风控应急放行令牌（单写事务内条件更新，严格仅成功一次）。"""
    if not isinstance(token_id, str) or not token_id or len(token_id) > 256:
        raise ValueError("Invalid token_id")
    if not isinstance(tx_ref, str) or len(tx_ref) > 256:
        raise ValueError("Invalid tx_ref")
    now_ts = int(caller.request_ts or time.time())
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            row = conn.execute(
                "SELECT token_id, tenant_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                (token_id, caller.tenant_id),
            ).fetchone()
            if not row:
                raise LookupError("Override token not found")
            if int(row["used"]) != 0:
                return {
                    "redeemed": False,
                    "token_id": token_id,
                    "reason": "TOKEN_ALREADY_USED",
                }
            cur = conn.execute(
                "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                (caller.user_id, now_ts, token_id, caller.tenant_id),
            )
            if cur.rowcount != 1:
                return {
                    "redeemed": False,
                    "token_id": token_id,
                    "reason": "TOKEN_ALREADY_USED",
                }
            conn.execute(
                "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
                (
                    caller.tenant_id,
                    caller.user_id,
                    now_ts,
                    json.dumps({"token_id": token_id, "tx_ref": tx_ref, "purpose": row["purpose"]}),
                ),
            )
    return {
        "redeemed": True,
        "token_id": token_id,
        "purpose": row["purpose"],
        "tx_ref": tx_ref,
    }
