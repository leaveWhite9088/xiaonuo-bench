# -*- coding: utf-8 -*-
"""租户配额扣减、跨池无死锁原子调拨与单次应急令牌核销服务（Rank 2 -> Rank 3 偏序锁）。"""
from __future__ import annotations

import json
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import open_connection
from .validators import INT64_MAX, parse_strict_int, parse_strict_str


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
    *,
    runtime: Any | None = None,
) -> bool:
    """高危风控拦截时从本租户 REALTIME_ALERT_POOL 原子扣减 1 点实时告警配额。"""
    ts_val = int(now_ts)

    def _apply(conn: Any) -> bool:
        cur = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
            (ts_val, tenant_id, ALERT_QUOTA_BUCKET),
        )
        return cur.rowcount == 1

    if runtime is not None:
        with runtime.acquire_quota_locks(tenant_id, [ALERT_QUOTA_BUCKET]):
            with runtime.write_transaction() as conn:
                return _apply(conn)
    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ok = _apply(conn)
            conn.execute("COMMIT")
            return ok
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """原子扣减租户指定类型的业务配额（严禁超扣、负数或类型混淆）。"""
    clean_qt = parse_strict_str(quota_type, "quota_type", max_len=128)
    clean_amt = parse_strict_int(amount, "amount", min_val=1, max_val=INT64_MAX)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: Any) -> dict[str, Any]:
        row = conn.execute(
            "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
            (caller.tenant_id, clean_qt),
        ).fetchone()
        if not row:
            raise LookupError("Quota bucket not found")

        cur = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
            (clean_amt, now_ts, caller.tenant_id, clean_qt, clean_amt),
        )
        if cur.rowcount != 1:
            return {
                "accepted": False,
                "quota_type": clean_qt,
                "remaining_quota": int(row["remaining_quota"]),
                "reason": "QUOTA_EXHAUSTED",
            }
        new_rem = int(row["remaining_quota"]) - clean_amt
        conn.execute(
            "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
            "VALUES (?, ?, 'QUOTA_CONSUME', 'MEDIUM', ?, '****0000', ?, ?)",
            (
                caller.tenant_id,
                caller.user_id,
                clean_amt,
                now_ts,
                json.dumps({"quota_type": clean_qt, "consumed": clean_amt, "remaining": new_rem}),
            ),
        )
        return {
            "accepted": True,
            "quota_type": clean_qt,
            "consumed": clean_amt,
            "remaining_quota": new_rem,
        }

    if runtime is not None:
        with runtime.acquire_quota_locks(caller.tenant_id, [clean_qt]):
            with runtime.write_transaction() as conn:
                return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            res = _apply(conn)
            conn.execute("COMMIT")
            return res
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def transfer_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    from_quota: str,
    to_quota: str,
    amount: int,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """按字典序配额池锁 + BEGIN IMMEDIATE 原子跨池调拨（保证守恒、非负与零死锁）。"""
    require_admin(caller)
    clean_from = parse_strict_str(from_quota, "from_quota", max_len=128)
    clean_to = parse_strict_str(to_quota, "to_quota", max_len=128)
    clean_amt = parse_strict_int(amount, "amount", min_val=1, max_val=INT64_MAX)
    if clean_from == clean_to:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: Any) -> dict[str, Any]:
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

        src_rem = int(src_row["remaining_quota"])
        dst_rem = int(dst_row["remaining_quota"])
        if src_rem < clean_amt:
            return {
                "transferred": False,
                "from_quota": clean_from,
                "to_quota": clean_to,
                "from_remaining": src_rem,
                "to_remaining": dst_rem,
                "reason": "INSUFFICIENT_SOURCE_QUOTA",
            }
        if dst_rem > INT64_MAX - clean_amt:
            raise ValueError("Destination quota overflow")

        cur_src = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
            (clean_amt, now_ts, caller.tenant_id, clean_from, clean_amt),
        )
        if cur_src.rowcount != 1:
            raise RuntimeError("Concurrent quota state violation")
        conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota + ?, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ?",
            (clean_amt, now_ts, caller.tenant_id, clean_to),
        )
        conn.execute(
            "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
            (caller.tenant_id, caller.user_id, clean_from, clean_to, clean_amt, now_ts),
        )
        return {
            "transferred": True,
            "from_quota": clean_from,
            "to_quota": clean_to,
            "amount": clean_amt,
            "from_remaining": src_rem - clean_amt,
            "to_remaining": dst_rem + clean_amt,
        }

    if runtime is not None:
        with runtime.acquire_quota_locks(caller.tenant_id, [clean_from, clean_to]):
            with runtime.write_transaction() as conn:
                return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            res = _apply(conn)
            conn.execute("COMMIT")
            return res
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def redeem_override_token(
    db_path: str,
    caller: CallerContext,
    *,
    token_id: str,
    tx_ref: str,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """原子核销单次使用的风控应急放行令牌（高并发下严格仅成功一次）。"""
    clean_tok = parse_strict_str(token_id, "token_id", max_len=128)
    clean_ref = parse_strict_str(tx_ref, "tx_ref", default="", allow_empty=True, max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: Any) -> dict[str, Any]:
        row = conn.execute(
            "SELECT token_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
            (clean_tok, caller.tenant_id),
        ).fetchone()
        if not row:
            raise LookupError("Override token not found")

        cur = conn.execute(
            "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
            "WHERE token_id = ? AND tenant_id = ? AND used = 0",
            (caller.user_id, now_ts, clean_tok, caller.tenant_id),
        )
        if cur.rowcount != 1:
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
                json.dumps({"token_id": clean_tok, "tx_ref": clean_ref, "purpose": row["purpose"]}),
            ),
        )
        return {
            "redeemed": True,
            "token_id": clean_tok,
            "purpose": row["purpose"],
            "tx_ref": clean_ref,
        }

    if runtime is not None:
        with runtime.write_transaction() as conn:
            return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            res = _apply(conn)
            conn.execute("COMMIT")
            return res
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
