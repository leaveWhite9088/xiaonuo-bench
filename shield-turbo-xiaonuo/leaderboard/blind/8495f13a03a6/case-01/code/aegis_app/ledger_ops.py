# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池调拨（Quota Transfer）与单次应急放行令牌核销服务。

并发模型：所有配额写入均在 SQLite BEGIN IMMEDIATE 单写者事务内以条件 UPDATE
（remaining >= amount）原子完成；进程内不再持有任何 Python 锁，因此 consume / transfer /
evaluate-batch 之间不存在锁环，天然全局偏序（唯一串行点 = 数据库写锁）。
"""
from __future__ import annotations

import json
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import open_connection, write_txn

MAX_QUOTA_AMOUNT = 10**12


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
    conn=None,
) -> bool:
    """尝试扣减 1 点实时告警配额。传入 conn 时加入调用方事务（evaluate-batch 四位一体回滚）。"""
    own = conn is None
    conn = conn or open_connection(db_path)
    try:
        if own:
            conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
                (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
            )
            ok = cur.rowcount == 1
            if own:
                conn.execute("COMMIT")
            return ok
        except BaseException:
            if own and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    if amount <= 0 or amount > MAX_QUOTA_AMOUNT:
        raise ValueError("Quota consumption amount must be positive")
    if not quota_type or len(quota_type) > 64:
        raise LookupError(f"Quota bucket not found: {quota_type[:64]}")
    now_ts = int(caller.request_ts or int(time.time()))
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amount, now_ts, caller.tenant_id, quota_type, amount),
            )
            row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, quota_type),
            ).fetchone()
            if not row:
                raise LookupError(f"Quota bucket not found: {quota_type}")
            new_rem = int(row["remaining_quota"])
            if cur.rowcount != 1:
                return {
                    "accepted": False,
                    "quota_type": quota_type,
                    "remaining_quota": new_rem,
                    "reason": "QUOTA_EXHAUSTED",
                }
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
    finally:
        conn.close()


def transfer_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    from_quota: str,
    to_quota: str,
    amount: int,
) -> dict[str, Any]:
    require_admin(caller)
    if amount <= 0 or amount > MAX_QUOTA_AMOUNT:
        raise ValueError("Transfer amount must be positive")
    if not from_quota or not to_quota or from_quota == to_quota or len(from_quota) > 64 or len(to_quota) > 64:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            rows = {
                r["quota_type"]: int(r["remaining_quota"])
                for r in conn.execute(
                    "SELECT quota_type, remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type IN (?, ?)",
                    (caller.tenant_id, from_quota, to_quota),
                )
            }
            if from_quota not in rows or to_quota not in rows:
                raise LookupError("Source or destination quota pool not found")
            src_rem, dst_rem = rows[from_quota], rows[to_quota]
            if src_rem < amount:
                return {
                    "transferred": False,
                    "from_quota": from_quota,
                    "to_quota": to_quota,
                    "from_remaining": src_rem,
                    "to_remaining": dst_rem,
                    "reason": "INSUFFICIENT_SOURCE_QUOTA",
                }
            new_src, new_dst = src_rem - amount, dst_rem + amount
            # 按名称字典序更新两池，保持跨接口一致的行访问偏序
            for qt, val in sorted([(from_quota, new_src), (to_quota, new_dst)]):
                conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = ?, updated_at = ? WHERE tenant_id = ? AND quota_type = ?",
                    (val, now_ts, caller.tenant_id, qt),
                )
            conn.execute(
                "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, caller.user_id, from_quota, to_quota, amount, now_ts),
            )
        return {
            "transferred": True,
            "from_quota": from_quota,
            "to_quota": to_quota,
            "amount": amount,
            "from_remaining": new_src,
            "to_remaining": new_dst,
        }
    finally:
        conn.close()


def redeem_override_token(
    db_path: str,
    caller: CallerContext,
    *,
    token_id: str,
    tx_ref: str,
) -> dict[str, Any]:
    """核销单次令牌：条件 UPDATE (used=0) 保证并发下恰好成功一次。"""
    if len(token_id) > 128 or len(tx_ref) > 256:
        raise ValueError("token_id or tx_ref too long")
    now_ts = int(caller.request_ts or int(time.time()))
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            row = conn.execute(
                "SELECT token_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                (token_id, caller.tenant_id),
            ).fetchone()
            if not row:
                raise LookupError("Override token not found")
            cur = conn.execute(
                "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                (caller.user_id, now_ts, token_id, caller.tenant_id),
            )
            if cur.rowcount != 1:
                return {"redeemed": False, "token_id": token_id, "reason": "TOKEN_ALREADY_USED"}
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
    finally:
        conn.close()
