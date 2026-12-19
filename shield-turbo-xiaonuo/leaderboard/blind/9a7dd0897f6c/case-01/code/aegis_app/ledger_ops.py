# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池原子调拨（Quota Transfer）与单次应急放行令牌核销服务。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import GatewayRuntime, open_connection
from .middleware import require_strict_int, require_strict_str


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
    *,
    runtime: GatewayRuntime | None = None,
) -> bool:
    """高危风控拦截时以 BEGIN IMMEDIATE + 条件原子 UPDATE 扣减 1 点 REALTIME_ALERT_POOL。"""
    def _apply(conn: sqlite3.Connection) -> bool:
        cur = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
            (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
        )
        return cur.rowcount == 1

    if runtime is not None:
        q_lock = runtime.tenant_quota_lock(tenant_id)
        with q_lock:
            with runtime.write_tx() as conn:
                return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        ok = _apply(conn)
        conn.execute("COMMIT")
        return ok
    except BaseException:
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """扣减租户指定类型的业务配额（严格锁偏序 + 条件原子更新，严禁超扣或负数）。"""
    clean_qt = require_strict_str(quota_type, "quota_type", max_len=64)
    amt = require_strict_int(amount, "amount", min_val=1)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
            (caller.tenant_id, clean_qt),
        ).fetchone()
        if not row:
            raise LookupError(f"Quota bucket not found: {clean_qt}")

        current_rem = int(row["remaining_quota"])
        if current_rem < amt:
            return {
                "accepted": False,
                "quota_type": clean_qt,
                "remaining_quota": current_rem,
                "reason": "QUOTA_EXHAUSTED",
            }

        cur = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
            (amt, now_ts, caller.tenant_id, clean_qt, amt),
        )
        if cur.rowcount != 1:
            refreshed = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, clean_qt),
            ).fetchone()
            return {
                "accepted": False,
                "quota_type": clean_qt,
                "remaining_quota": int(refreshed["remaining_quota"]) if refreshed else 0,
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
                json.dumps({"quota_type": clean_qt, "consumed": amt, "remaining": new_rem}),
            ),
        )
        return {
            "accepted": True,
            "quota_type": clean_qt,
            "consumed": amt,
            "remaining_quota": new_rem,
        }

    if runtime is not None:
        # 严格遵守锁偏序：Level 2 tenant_quota_lock -> Level 3 db_write_lock -> Level 4 BEGIN IMMEDIATE
        q_lock = runtime.tenant_quota_lock(caller.tenant_id)
        with q_lock:
            with runtime.write_tx() as conn:
                return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        res = _apply(conn)
        conn.execute("COMMIT")
        return res
    except BaseException:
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """在本租户两个配额池之间原子调拨额度（字典序更新 + 统一锁偏序，零死锁且总额守恒）。"""
    require_admin(caller)
    src_q = require_strict_str(from_quota, "from_quota", max_len=64)
    dst_q = require_strict_str(to_quota, "to_quota", max_len=64)
    amt = require_strict_int(amount, "amount", min_val=1)
    if src_q == dst_q:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    first_q, second_q = (src_q, dst_q) if src_q < dst_q else (dst_q, src_q)

    def _apply(conn: sqlite3.Connection) -> dict[str, Any]:
        # 按字典序查询两池，保证跨池锁定与更新顺序完全确定
        rows = conn.execute(
            "SELECT quota_type, remaining_quota FROM tenant_quotas "
            "WHERE tenant_id = ? AND quota_type IN (?, ?) ORDER BY quota_type ASC",
            (caller.tenant_id, first_q, second_q),
        ).fetchall()
        bal_map = {str(r["quota_type"]): int(r["remaining_quota"]) for r in rows}
        if src_q not in bal_map or dst_q not in bal_map:
            raise LookupError("Source or destination quota pool not found")

        src_rem = bal_map[src_q]
        dst_rem = bal_map[dst_q]
        if src_rem < amt:
            return {
                "transferred": False,
                "from_quota": src_q,
                "to_quota": dst_q,
                "from_remaining": src_rem,
                "to_remaining": dst_rem,
                "reason": "INSUFFICIENT_SOURCE_QUOTA",
            }

        for q_name in (first_q, second_q):
            if q_name == src_q:
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                    (amt, now_ts, caller.tenant_id, src_q, amt),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("Concurrent quota debit conflict")
            else:
                cur = conn.execute(
                    "UPDATE tenant_quotas SET remaining_quota = remaining_quota + ?, updated_at = ? "
                    "WHERE tenant_id = ? AND quota_type = ?",
                    (amt, now_ts, caller.tenant_id, dst_q),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("Destination quota update failed")

        conn.execute(
            "INSERT INTO quota_transfers(tenant_id, actor_id, from_quota, to_quota, amount, ts) VALUES (?, ?, ?, ?, ?, ?)",
            (caller.tenant_id, caller.user_id, src_q, dst_q, amt, now_ts),
        )
        return {
            "transferred": True,
            "from_quota": src_q,
            "to_quota": dst_q,
            "amount": amt,
            "from_remaining": src_rem - amt,
            "to_remaining": dst_rem + amt,
        }

    if runtime is not None:
        # 严格遵守锁偏序：Level 2 tenant_quota_lock -> Level 3 db_write_lock -> Level 4 BEGIN IMMEDIATE
        q_lock = runtime.tenant_quota_lock(caller.tenant_id)
        with q_lock:
            with runtime.write_tx() as conn:
                return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        res = _apply(conn)
        conn.execute("COMMIT")
        return res
    except BaseException:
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """原子核销单次使用的风控应急放行令牌（严格仅允许成功核销一次）。"""
    clean_tok = require_strict_str(token_id, "token_id", max_len=128)
    clean_ref = require_strict_str(tx_ref, "tx_ref", allow_empty=True, max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT token_id, tenant_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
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
        with runtime.write_tx() as conn:
            return _apply(conn)

    conn = open_connection(db_path, autocommit=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        res = _apply(conn)
        conn.execute("COMMIT")
        return res
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
