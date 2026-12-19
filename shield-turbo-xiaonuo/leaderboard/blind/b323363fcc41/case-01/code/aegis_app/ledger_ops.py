# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池原子调拨与单次应急放行令牌核销服务（BEGIN IMMEDIATE 全局统一串行）。"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import borrow_connection
from .validation import parse_strict_int


def try_consume_realtime_alert_quota_conn(
    conn: sqlite3.Connection,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """在调用方已持有的 BEGIN IMMEDIATE 写事务内原子扣减 1 点 REALTIME_ALERT_POOL（零跨层死锁，随批次强原子回滚）。"""
    cur = conn.execute(
        "UPDATE tenant_quotas SET remaining_quota = remaining_quota - 1, updated_at = ? "
        "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= 1",
        (int(now_ts), tenant_id, ALERT_QUOTA_BUCKET),
    )
    return cur.rowcount == 1


def try_consume_realtime_alert_quota(
    db_path: str,
    tenant_id: str,
    now_ts: int,
) -> bool:
    """独立事务入口：高危风控拦截时从本租户 REALTIME_ALERT_POOL 原子扣减 1 点实时告警配额。"""
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ok = try_consume_realtime_alert_quota_conn(conn, tenant_id, now_ts)
        conn.execute("COMMIT")
        return ok


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """原子扣减租户指定类型的业务配额并返回剩余额度（高并发下严禁超扣或负数）。"""
    amt = parse_strict_int(amount, "amount", min_val=1)
    qtype = str(quota_type or "").strip()
    if not qtype:
        raise ValueError("quota_type is required")
    now_ts = int(caller.request_ts or int(time.time()))

    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
            "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
            (amt, now_ts, caller.tenant_id, qtype, amt),
        )
        if cur.rowcount == 0:
            row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, qtype),
            ).fetchone()
            conn.execute("ROLLBACK")
            if not row:
                raise LookupError(f"Quota bucket not found: {qtype}")
            return {
                "accepted": False,
                "quota_type": qtype,
                "remaining_quota": int(row["remaining_quota"]),
                "reason": "QUOTA_EXHAUSTED",
            }

        rem_row = conn.execute(
            "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
            (caller.tenant_id, qtype),
        ).fetchone()
        new_rem = int(rem_row["remaining_quota"])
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
    """在本租户两个配额池之间原子调拨额度（BEGIN IMMEDIATE + 字典序读取，与告警扣减零死锁且总额严格守恒）。"""
    require_admin(caller)
    amt = parse_strict_int(amount, "amount", min_val=1)
    src_q = str(from_quota or "").strip()
    dst_q = str(to_quota or "").strip()
    if not src_q or not dst_q or src_q == dst_q:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    # 按字典序固定访问两池顺序，配合单个 BEGIN IMMEDIATE 事务，彻底消除双向交叉调拨与告警扣减之间的死锁
    ordered_pair = (src_q, dst_q) if src_q < dst_q else (dst_q, src_q)

    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT quota_type, remaining_quota FROM tenant_quotas "
            "WHERE tenant_id = ? AND quota_type IN (?, ?) ORDER BY quota_type ASC",
            (caller.tenant_id, ordered_pair[0], ordered_pair[1]),
        ).fetchall()
        bal = {r["quota_type"]: int(r["remaining_quota"]) for r in rows}
        if src_q not in bal or dst_q not in bal:
            conn.execute("ROLLBACK")
            raise LookupError("Source or destination quota pool not found")

        src_rem = bal[src_q]
        dst_rem = bal[dst_q]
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
    """原子核销单次使用的风控应急放行令牌（高并发下严格仅成功核销一次）。"""
    tid = str(token_id or "").strip()
    if not tid:
        raise ValueError("token_id is required")
    now_ts = int(caller.request_ts or int(time.time()))

    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
            "WHERE token_id = ? AND tenant_id = ? AND used = 0",
            (caller.user_id, now_ts, tid, caller.tenant_id),
        )
        if cur.rowcount == 0:
            row = conn.execute(
                "SELECT token_id FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                (tid, caller.tenant_id),
            ).fetchone()
            conn.execute("ROLLBACK")
            if not row:
                raise LookupError("Override token not found")
            return {
                "redeemed": False,
                "token_id": tid,
                "reason": "TOKEN_ALREADY_USED",
            }

        p_row = conn.execute(
            "SELECT purpose FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
            (tid, caller.tenant_id),
        ).fetchone()
        purpose = str(p_row["purpose"]) if p_row else ""
        conn.execute(
            "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
            "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
            (
                caller.tenant_id,
                caller.user_id,
                now_ts,
                json.dumps({"token_id": tid, "tx_ref": tx_ref, "purpose": purpose}),
            ),
        )
        conn.execute("COMMIT")
        return {
            "redeemed": True,
            "token_id": tid,
            "purpose": purpose,
            "tx_ref": tx_ref,
        }
