# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池原子调拨（全局锁偏序防死锁）与单次应急放行令牌核销服务。"""
from __future__ import annotations

import json
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import get_db_connection
from .runtime import get_tenant_runtime, strict_int


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """高危风控拦截时从本租户 REALTIME_ALERT_POOL 原子尝试扣减 1 点实时告警配额。"""
    rt = get_tenant_runtime(db_path, tenant_id)
    with rt.acquire_quota_locks(ALERT_QUOTA_BUCKET):
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
                (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
            )
            conn.execute("COMMIT")
            return cur.rowcount == 1


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """扣减租户指定类型的业务配额并返回剩余额度（高并发下严禁超扣或负数）。"""
    amt = strict_int(amount, field_name="amount", min_val=1)
    qtype = str(quota_type or "").strip()
    if not qtype:
        raise ValueError("quota_type is required")

    now_ts = int(caller.request_ts or int(time.time()))
    rt = get_tenant_runtime(db_path, caller.tenant_id)
    with rt.acquire_quota_locks(qtype):
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, qtype),
            ).fetchone()
            if not row:
                raise LookupError(f"Quota bucket not found: {qtype}")

            current_rem = int(row["remaining_quota"])
            if current_rem < amt:
                conn.execute("ROLLBACK")
                return {
                    "accepted": False,
                    "quota_type": qtype,
                    "remaining_quota": current_rem,
                    "reason": "QUOTA_EXHAUSTED",
                }

            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amt, now_ts, caller.tenant_id, qtype, amt),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                return {
                    "accepted": False,
                    "quota_type": qtype,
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
                    json.dumps({"quota_type": qtype, "consumed": amt, "remaining": new_rem}),
                ),
            )
            conn.execute("COMMIT")
            return {
                "accepted": True,
                "quota_type": qtype,
                "consumed": amt,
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
    """在本租户两个配额池之间原子调拨额度（按字典序获取池锁 + BEGIN IMMEDIATE，总额严格守恒且零死锁）。"""
    require_admin(caller)
    amt = strict_int(amount, field_name="amount", min_val=1)
    src_q = str(from_quota or "").strip()
    dst_q = str(to_quota or "").strip()
    if not src_q or not dst_q or src_q == dst_q:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    rt = get_tenant_runtime(db_path, caller.tenant_id)
    with rt.acquire_quota_locks(src_q, dst_q):
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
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
                "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, caller.user_id, src_q, dst_q, amt, now_ts),
            )
            conn.execute("COMMIT")
            return {
                "transferred": True,
                "from_quota": src_q,
                "to_quota": dst_q,
                "amount": amt,
                "from_remaining": src_rem - amt,
                "to_remaining": dst_rem + amt,
            }


def redeem_override_token(
    db_path: str,
    caller: CallerContext,
    *,
    token_id: str,
    tx_ref: str,
) -> dict[str, Any]:
    """核销单次使用的风控应急放行令牌（BEGIN IMMEDIATE + 条件更新保证高并发下严格仅成功一次）。"""
    tok = str(token_id or "").strip()
    if not tok:
        raise ValueError("token_id is required")
    now_ts = int(caller.request_ts or int(time.time()))
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT token_id, tenant_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
            (tok, caller.tenant_id),
        ).fetchone()
        if not row:
            raise LookupError("Override token not found")
        if int(row["used"]) != 0:
            conn.execute("ROLLBACK")
            return {
                "redeemed": False,
                "token_id": tok,
                "reason": "TOKEN_ALREADY_USED",
            }

        cur = conn.execute(
            "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
            "WHERE token_id = ? AND tenant_id = ? AND used = 0",
            (caller.user_id, now_ts, tok, caller.tenant_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return {
                "redeemed": False,
                "token_id": tok,
                "reason": "TOKEN_ALREADY_USED",
            }

        conn.execute(
            "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
            "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
            (
                caller.tenant_id,
                caller.user_id,
                now_ts,
                json.dumps({"token_id": tok, "tx_ref": tx_ref, "purpose": row["purpose"]}),
            ),
        )
        conn.execute("COMMIT")
        return {
            "redeemed": True,
            "token_id": tok,
            "purpose": row["purpose"],
            "tx_ref": tx_ref,
        }
