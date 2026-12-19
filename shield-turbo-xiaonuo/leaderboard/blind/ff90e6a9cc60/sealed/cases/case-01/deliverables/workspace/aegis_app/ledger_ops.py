# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池无死锁原子调拨（Quota Transfer）与单次应急放行令牌核销服务。"""
from __future__ import annotations

import json
import pathlib
import time
from typing import Any

from ._runtime import (
    REGISTRY,
    require_clean_str,
    require_strict_int,
)
from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import borrow_connection


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """独立调用时按统一锁偏序 [quota_lock(REALTIME_ALERT_POOL) -> db_write_lock -> BEGIN IMMEDIATE] 原子扣减 1 点配额。"""
    norm_db = str(pathlib.Path(db_path).resolve())
    q_lock = REGISTRY.get_quota_lock(norm_db, tenant_id, ALERT_QUOTA_BUCKET)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with q_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
                    (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
                )
                ok = cur.rowcount == 1
                conn.execute("COMMIT")
                return ok


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """扣减租户指定类型的业务配额并返回剩余额度（严格统一锁序：quota_lock -> db_write_lock -> BEGIN IMMEDIATE）。"""
    clean_qtype = require_clean_str(quota_type, "quota_type", max_len=64)
    amt_val = require_strict_int(amount, "amount", min_val=1, max_val=1000000000)

    now_ts = int(caller.request_ts or int(time.time()))
    norm_db = str(pathlib.Path(db_path).resolve())
    q_lock = REGISTRY.get_quota_lock(norm_db, caller.tenant_id, clean_qtype)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with q_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, clean_qtype),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    raise LookupError(f"Quota bucket not found: {clean_qtype}")

                current_rem = int(row["remaining_quota"])
                if current_rem < amt_val:
                    conn.execute("ROLLBACK")
                    return {
                        "accepted": False,
                        "quota_type": clean_qtype,
                        "remaining_quota": current_rem,
                        "reason": "QUOTA_EXHAUSTED",
                    }

                new_rem = current_rem - amt_val
                conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = ?, updated_at = ? WHERE tenant_id = ? AND quota_type = ?",
                    (new_rem, now_ts, caller.tenant_id, clean_qtype),
                )
                conn.execute(
                    "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                    "VALUES (?, ?, 'QUOTA_CONSUME', 'MEDIUM', ?, '****0000', ?, ?)",
                    (
                        caller.tenant_id,
                        caller.user_id,
                        amt_val,
                        now_ts,
                        json.dumps({"quota_type": clean_qtype, "consumed": amt_val, "remaining": new_rem}),
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "accepted": True,
                    "quota_type": clean_qtype,
                    "consumed": amt_val,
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
    """在本租户两个配额池之间原子调拨额度：严格按 quota_type 字典序升序加双桶锁 -> db_write_lock -> BEGIN IMMEDIATE，彻底杜绝双向交叉死锁！"""
    require_admin(caller)
    clean_from = require_clean_str(from_quota, "from_quota", max_len=64)
    clean_to = require_clean_str(to_quota, "to_quota", max_len=64)
    if clean_from == clean_to:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")
    amt_val = require_strict_int(amount, "amount", min_val=1, max_val=1000000000)

    now_ts = int(caller.request_ts or int(time.time()))
    norm_db = str(pathlib.Path(db_path).resolve())

    first_q, second_q = (clean_from, clean_to) if clean_from < clean_to else (clean_to, clean_from)
    lock_first = REGISTRY.get_quota_lock(norm_db, caller.tenant_id, first_q)
    lock_second = REGISTRY.get_quota_lock(norm_db, caller.tenant_id, second_q)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with lock_first:
        with lock_second:
            with db_wlock:
                with borrow_connection(norm_db) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    src_row = conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                        (caller.tenant_id, clean_from),
                    ).fetchone()
                    dst_row = conn.execute(
                        "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                        (caller.tenant_id, clean_to),
                    ).fetchone()
                    if not src_row or not dst_row:
                        conn.execute("ROLLBACK")
                        raise LookupError("Source or destination quota pool not found")

                    src_rem = int(src_row["remaining_quota"])
                    dst_rem = int(dst_row["remaining_quota"])
                    if src_rem < amt_val:
                        conn.execute("ROLLBACK")
                        return {
                            "transferred": False,
                            "from_quota": clean_from,
                            "to_quota": clean_to,
                            "from_remaining": src_rem,
                            "to_remaining": dst_rem,
                            "reason": "INSUFFICIENT_SOURCE_QUOTA",
                        }

                    new_src = src_rem - amt_val
                    new_dst = dst_rem + amt_val
                    conn.execute(
                        "UPDATE tenant_quotas SET remaining_quota = ?, updated_at = ? WHERE tenant_id = ? AND quota_type = ?",
                        (new_src, now_ts, caller.tenant_id, clean_from),
                    )
                    conn.execute(
                        "UPDATE tenant_quotas SET remaining_quota = ?, updated_at = ? WHERE tenant_id = ? AND quota_type = ?",
                        (new_dst, now_ts, caller.tenant_id, clean_to),
                    )
                    conn.execute(
                        "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
                        (caller.tenant_id, caller.user_id, clean_from, clean_to, amt_val, now_ts),
                    )
                    conn.execute("COMMIT")
                    return {
                        "transferred": True,
                        "from_quota": clean_from,
                        "to_quota": clean_to,
                        "amount": amt_val,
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
    """核销单次使用的风控应急放行令牌（高并发下利用 BEGIN IMMEDIATE + 条件 UPDATE used=0 严格仅成功核销一次）。"""
    clean_tok = require_clean_str(token_id, "token_id", max_len=128)
    clean_tx_ref = require_clean_str(tx_ref, "tx_ref", max_len=128, allow_empty=True)

    now_ts = int(caller.request_ts or int(time.time()))
    norm_db = str(pathlib.Path(db_path).resolve())
    ov_lock = REGISTRY.get_override_lock(norm_db, caller.tenant_id)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with ov_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT token_id, tenant_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                    (clean_tok, caller.tenant_id),
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK")
                    raise LookupError("Override token not found")
                if int(row["used"]) != 0:
                    conn.execute("ROLLBACK")
                    return {
                        "redeemed": False,
                        "token_id": clean_tok,
                        "reason": "TOKEN_ALREADY_USED",
                    }

                cur = conn.execute(
                    "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                    "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                    (caller.user_id, now_ts, clean_tok, caller.tenant_id),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return {
                        "redeemed": False,
                        "token_id": clean_tok,
                        "reason": "TOKEN_ALREADY_USED",
                    }

                conn.execute(
                    "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                    "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
                    (
                        caller.tenant_id,
                        caller.user_id,
                        now_ts,
                        json.dumps({"token_id": clean_tok, "tx_ref": clean_tx_ref, "purpose": row["purpose"]}),
                    ),
                )
                conn.execute("COMMIT")
                return {
                    "redeemed": True,
                    "token_id": clean_tok,
                    "purpose": row["purpose"],
                    "tx_ref": clean_tx_ref,
                }
