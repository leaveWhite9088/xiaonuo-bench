# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池无死锁原子调拨（Quota Transfer）与单次应急放行令牌核销服务。"""
from __future__ import annotations

import json
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET, INT64_MAX
from .middleware import parse_strict_int, parse_strict_str
from .state import EngineContext, get_engine


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
    *,
    engine: EngineContext | None = None,
) -> bool:
    """高危风控拦截时按全局锁偏序（Level 2 -> Level 3 BEGIN IMMEDIATE）原子扣减 1 点告警配额。"""
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.acquire_quota_locks(ALERT_QUOTA_BUCKET):
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
                    (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return False
                conn.execute("COMMIT")
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """按严格锁偏序（Level 2 配额锁 -> Level 3 BEGIN IMMEDIATE）原子扣减租户配额，杜绝并发超扣。"""
    q_type = parse_strict_str(quota_type, "quota_type", max_len=64)
    amt = parse_strict_int(amount, "amount", min_val=1)
    now_ts = int(caller.request_ts or int(time.time()))

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.acquire_quota_locks(q_type):
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, q_type),
                ).fetchone()
                if not row:
                    raise LookupError(f"Quota bucket not found: {q_type}")

                current_rem = int(row["remaining_quota"])
                if current_rem < amt:
                    conn.execute("ROLLBACK")
                    return {
                        "accepted": False,
                        "quota_type": q_type,
                        "remaining_quota": current_rem,
                        "reason": "QUOTA_EXHAUSTED",
                    }

                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (amt, now_ts, caller.tenant_id, q_type, amt),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {
                        "accepted": False,
                        "quota_type": q_type,
                        "remaining_quota": current_rem,
                        "reason": "QUOTA_EXHAUSTED",
                    }

                new_rem = current_rem - amt
                conn.execute(
                    "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                    "VALUES (?, ?, 'QUOTA_CONSUME', 'MEDIUM', ?, '****0000', ?, ?)",
                    (
                        caller.tenant_id,
                        caller.user_id,
                        amt,
                        now_ts,
                        json.dumps({"quota_type": q_type, "consumed": amt, "remaining": new_rem}),
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "accepted": True,
                    "quota_type": q_type,
                    "consumed": amt,
                    "remaining_quota": new_rem,
                }
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


def transfer_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    from_quota: str,
    to_quota: str,
    amount: int,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """按字典序全局锁偏序（sorted(from_quota, to_quota) -> BEGIN IMMEDIATE）执行跨池原子调拨，总额严守恒且零死锁。"""
    require_admin(caller)
    src_q = parse_strict_str(from_quota, "from_quota", max_len=64)
    dst_q = parse_strict_str(to_quota, "to_quota", max_len=64)
    amt = parse_strict_int(amount, "amount", min_val=1)
    if src_q == dst_q:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    # Level 2（严格字典序双池锁）-> Level 3（SQLite BEGIN IMMEDIATE）
    with tenant.acquire_quota_locks(src_q, dst_q):
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                src_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, src_q),
                ).fetchone()
                dst_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, dst_q),
                ).fetchone()
                if not src_row or not dst_row:
                    raise LookupError("Source or destination quota pool not found")

                src_rem = int(src_row["remaining_quota"])
                dst_rem = int(dst_row["remaining_quota"])
                if src_rem < amt:
                    conn.execute("ROLLBACK")
                    return {
                        "transferred": False,
                        "from_quota": src_q,
                        "to_quota": dst_q,
                        "from_remaining": src_rem,
                        "to_remaining": dst_rem,
                        "reason": "INSUFFICIENT_SOURCE_QUOTA",
                    }
                if dst_rem + amt > INT64_MAX:
                    raise ValueError("Destination quota would exceed 64-bit integer bounds")

                new_src = src_rem - amt
                new_dst = dst_rem + amt
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (amt, now_ts, caller.tenant_id, src_q, amt),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {
                        "transferred": False,
                        "from_quota": src_q,
                        "to_quota": dst_q,
                        "from_remaining": src_rem,
                        "to_remaining": dst_rem,
                        "reason": "INSUFFICIENT_SOURCE_QUOTA",
                    }
                conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota + ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ?",
                    (amt, now_ts, caller.tenant_id, dst_q),
                )
                conn.execute(
                    "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (caller.tenant_id, caller.user_id, src_q, dst_q, amt, now_ts),
                )
                conn.execute("COMMIT")
                return {
                    "transferred": True,
                    "from_quota": src_q,
                    "to_quota": dst_q,
                    "amount": amt,
                    "from_remaining": new_src,
                    "to_remaining": new_dst,
                }
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise


def redeem_override_token(
    db_path: str,
    caller: CallerContext,
    *,
    token_id: str,
    tx_ref: str,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """原子核销单次应急放行令牌（高并发下严格确保仅成功一次）。"""
    tid = parse_strict_str(token_id, "token_id", max_len=128)
    tref = parse_strict_str(tx_ref, "tx_ref", required=False, max_len=128, default="")
    now_ts = int(caller.request_ts or int(time.time()))

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.token_lock:
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                    "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                    (caller.user_id, now_ts, tid, caller.tenant_id),
                )
                if cur.rowcount == 0:
                    exists = conn.execute(
                        "SELECT used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                        (tid, caller.tenant_id),
                    ).fetchone()
                    conn.execute("ROLLBACK")
                    if not exists:
                        raise LookupError("Override token not found")
                    return {
                        "redeemed": False,
                        "token_id": tid,
                        "reason": "TOKEN_ALREADY_USED",
                    }

                row = conn.execute(
                    "SELECT purpose FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                    (tid, caller.tenant_id),
                ).fetchone()
                purpose = str(row["purpose"]) if row else ""

                conn.execute(
                    "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                    "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
                    (
                        caller.tenant_id,
                        caller.user_id,
                        now_ts,
                        json.dumps({"token_id": tid, "tx_ref": tref, "purpose": purpose}),
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "redeemed": True,
                    "token_id": tid,
                    "purpose": purpose,
                    "tx_ref": tref,
                }
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
