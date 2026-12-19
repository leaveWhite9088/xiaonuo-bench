# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池原子调拨与单次应急放行令牌核销服务（严格三层锁偏序）。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import get_runtime, write_transaction
from .middleware import parse_strict_int, validate_safe_id


def try_consume_realtime_alert_quota_in_tx(
    conn: sqlite3.Connection,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """在调用方已持 Level 1->2->3 锁并开启的 BEGIN IMMEDIATE 事务内原子条件扣减 1 点告警配额。"""
    cur = conn.execute(
        "UPDATE tenant_quotas "
        "SET remaining_quota = remaining_quota - 1, updated_at = ? "
        "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
        (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
    )
    return cur.rowcount == 1


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """独立调用入口：按 L1(tenant) -> L2(ALERT_QUOTA_BUCKET) -> L3(sqlite_write) 原子扣减 1 点。"""
    rt = get_runtime(db_path)
    tenant_rt = rt.tenant(tenant_id)
    with tenant_rt.lock:
        with rt.acquire_quota_locks(tenant_id, (ALERT_QUOTA_BUCKET,)):
            with write_transaction(db_path) as conn:
                return try_consume_realtime_alert_quota_in_tx(conn, tenant_id, now_ts)


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """原子条件扣减租户指定配额池余量，高并发下严禁超扣或负数。"""
    clean_quota = validate_safe_id(quota_type, field="quota_type", max_len=64)
    amt = parse_strict_int(amount, field="amount", min_val=1)
    now_ts = int(caller.request_ts or int(time.time()))

    rt = get_runtime(db_path)
    tenant_rt = rt.tenant(caller.tenant_id)
    with tenant_rt.lock:
        with rt.acquire_quota_locks(caller.tenant_id, (clean_quota,)):
            with write_transaction(db_path) as conn:
                row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, clean_quota),
                ).fetchone()
                if not row:
                    raise LookupError(f"Quota bucket not found: {clean_quota}")

                cur = conn.execute(
                    "UPDATE tenant_quotas "
                    "SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (amt, now_ts, caller.tenant_id, clean_quota, amt),
                )
                if cur.rowcount != 1:
                    return {
                        "accepted": False,
                        "quota_type": clean_quota,
                        "remaining_quota": int(row["remaining_quota"]),
                        "reason": "QUOTA_EXHAUSTED",
                    }

                new_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, clean_quota),
                ).fetchone()
                new_rem = int(new_row["remaining_quota"])
                conn.execute(
                    "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                    "VALUES (?, ?, 'QUOTA_CONSUME', 'MEDIUM', ?, '****0000', ?, ?)",
                    (
                        caller.tenant_id,
                        caller.user_id,
                        amt,
                        now_ts,
                        json.dumps({"quota_type": clean_quota, "consumed": amt, "remaining": new_rem}),
                    ),
                )
                return {
                    "accepted": True,
                    "quota_type": clean_quota,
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
    """跨池原子调拨额度：按 L1(tenant) -> L2(字典序双池) -> L3(BEGIN IMMEDIATE) 严格锁偏序零死锁。"""
    require_admin(caller)
    clean_from = validate_safe_id(from_quota, field="from_quota", max_len=64)
    clean_to = validate_safe_id(to_quota, field="to_quota", max_len=64)
    if clean_from == clean_to:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")
    amt = parse_strict_int(amount, field="amount", min_val=1)
    now_ts = int(caller.request_ts or int(time.time()))

    rt = get_runtime(db_path)
    tenant_rt = rt.tenant(caller.tenant_id)
    with tenant_rt.lock:
        with rt.acquire_quota_locks(caller.tenant_id, (clean_from, clean_to)):
            with write_transaction(db_path) as conn:
                src_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, clean_from),
                ).fetchone()
                dst_row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, clean_to),
                ).fetchone()
                if not src_row or not dst_row:
                    raise LookupError("Source or destination quota pool not found")

                cur_src = conn.execute(
                    "UPDATE tenant_quotas "
                    "SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (amt, now_ts, caller.tenant_id, clean_from, amt),
                )
                if cur_src.rowcount != 1:
                    return {
                        "transferred": False,
                        "from_quota": clean_from,
                        "to_quota": clean_to,
                        "from_remaining": int(src_row["remaining_quota"]),
                        "to_remaining": int(dst_row["remaining_quota"]),
                        "reason": "INSUFFICIENT_SOURCE_QUOTA",
                    }

                cur_dst = conn.execute(
                    "UPDATE tenant_quotas "
                    "SET remaining_quota = remaining_quota + ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ?",
                    (amt, now_ts, caller.tenant_id, clean_to),
                )
                if cur_dst.rowcount != 1:
                    raise RuntimeError("Destination quota update failed")

                conn.execute(
                    "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (caller.tenant_id, caller.user_id, clean_from, clean_to, amt, now_ts),
                )
                new_src = int(
                    conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                        (caller.tenant_id, clean_from),
                    ).fetchone()["remaining_quota"]
                )
                new_dst = int(
                    conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                        (caller.tenant_id, clean_to),
                    ).fetchone()["remaining_quota"]
                )
                return {
                    "transferred": True,
                    "from_quota": clean_from,
                    "to_quota": clean_to,
                    "amount": amt,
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
    """原子核销单次应急放行令牌（高并发下严格仅成功一次）。"""
    clean_token_id = validate_safe_id(token_id, field="token_id", max_len=128)
    clean_tx_ref = str(tx_ref or "").strip()
    if len(clean_tx_ref) > 128 or "\x00" in clean_tx_ref:
        raise ValueError("Invalid tx_ref")
    now_ts = int(caller.request_ts or int(time.time()))

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
            row = conn.execute(
                "SELECT token_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                (clean_token_id, caller.tenant_id),
            ).fetchone()
            if not row:
                raise LookupError("Override token not found")

            cur = conn.execute(
                "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                (caller.user_id, now_ts, clean_token_id, caller.tenant_id),
            )
            if cur.rowcount != 1:
                return {
                    "redeemed": False,
                    "token_id": clean_token_id,
                    "reason": "TOKEN_ALREADY_USED",
                }

            conn.execute(
                "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
                (
                    caller.tenant_id,
                    caller.user_id,
                    now_ts,
                    json.dumps({"token_id": clean_token_id, "tx_ref": clean_tx_ref, "purpose": row["purpose"]}),
                ),
            )
            return {
                "redeemed": True,
                "token_id": clean_token_id,
                "purpose": row["purpose"],
                "tx_ref": clean_tx_ref,
            }
