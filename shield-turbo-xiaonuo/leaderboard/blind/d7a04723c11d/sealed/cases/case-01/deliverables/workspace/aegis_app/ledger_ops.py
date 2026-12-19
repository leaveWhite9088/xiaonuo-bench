# -*- coding: utf-8 -*-
"""租户配额扣减、跨配额池调拨（Quota Transfer）与单次应急放行令牌核销服务。

并发与原子性改造要点：
- 所有配额扣减改为**单条条件 UPDATE**（`remaining_quota >= ?` 内嵌到 WHERE），
  由 SQLite 行级写锁保证「检查-扣减」原子，高并发下绝不超扣、绝不出现负数；
- 跨池调拨在**统一锁偏序**下完成：先取租户级 Python 互斥锁，再 `BEGIN IMMEDIATE`
  取得唯一写序，且**严格按配额池名字典序**依次更新，双向交叉调拨亦不可能形成环等待；
- 单次令牌核销改为条件 UPDATE（`used = 0`）并校验 rowcount，严格仅成功一次。
"""
from __future__ import annotations

import json
import time
from typing import Any

from .auth import CallerContext, require_admin
from .config import ALERT_QUOTA_BUCKET
from .db import tenant_write_lock, write_transaction


def _consume_alert_quota_conn(conn, tenant_id: str, now_ts: int) -> bool:
    """在给定（已开启事务的）连接内原子扣减 1 点 REALTIME_ALERT_POOL 告警配额。"""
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
    *,
    conn=None,
) -> bool:
    """高危风控拦截时从本租户 REALTIME_ALERT_POOL 尝试扣减 1 点实时告警配额。"""
    if conn is not None:
        return _consume_alert_quota_conn(conn, tenant_id, now_ts)
    with write_transaction(db_path) as owned:
        return _consume_alert_quota_conn(owned, tenant_id, now_ts)


def consume_tenant_quota(
    db_path: str,
    caller: CallerContext,
    *,
    quota_type: str,
    amount: int = 1,
) -> dict[str, Any]:
    """扣减租户指定类型的业务配额并返回剩余额度。"""
    if amount <= 0:
        raise ValueError("Quota consumption amount must be positive")
    now_ts = int(caller.request_ts or int(time.time()))
    lock = tenant_write_lock(caller.tenant_id)
    with lock:
        with write_transaction(db_path) as conn:
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amount, now_ts, caller.tenant_id, quota_type, amount),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, quota_type),
                ).fetchone()
                if not row:
                    raise LookupError(f"Quota bucket not found: {quota_type}")
                current_rem = int(row["remaining_quota"])
                return {
                    "accepted": False,
                    "quota_type": quota_type,
                    "remaining_quota": current_rem,
                    "reason": "QUOTA_EXHAUSTED",
                }

            row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, quota_type),
            ).fetchone()
            new_rem = int(row["remaining_quota"])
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
    """在本租户两个配额池之间调拨额度（须保证总额守恒、余额非负且高并发双向调拨零死锁）。"""
    require_admin(caller)
    if amount <= 0:
        raise ValueError("Transfer amount must be positive")
    if not from_quota or not to_quota or from_quota == to_quota:
        raise ValueError("Distinct non-empty from_quota and to_quota are required")

    now_ts = int(caller.request_ts or int(time.time()))
    lock = tenant_write_lock(caller.tenant_id)
    with lock:
        with write_transaction(db_path) as conn:
            # 统一按池名字典序加锁/更新，双向交叉调拨不会形成环等待
            first_pool, second_pool = (from_quota, to_quota) if from_quota < to_quota else (to_quota, from_quota)
            first_row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, first_pool),
            ).fetchone()
            second_row = conn.execute(
                "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                (caller.tenant_id, second_pool),
            ).fetchone()
            if not first_row or not second_row:
                raise LookupError("Source or destination quota pool not found")

            rem_by_pool = {
                first_pool: int(first_row["remaining_quota"]),
                second_pool: int(second_row["remaining_quota"]),
            }
            src_rem = rem_by_pool[from_quota]
            dst_rem = rem_by_pool[to_quota]
            if src_rem < amount:
                return {
                    "transferred": False,
                    "from_quota": from_quota,
                    "to_quota": to_quota,
                    "from_remaining": src_rem,
                    "to_remaining": dst_rem,
                    "reason": "INSUFFICIENT_SOURCE_QUOTA",
                }

            # 条件扣减：源池余额必须足够，避免与并发 evaluate-batch 告警配额扣减竞争时超扣
            cur = conn.execute(
                "UPDATE tenant_quotas SET remaining_quota = remaining_quota - ?, updated_at = ? "
                "WHERE tenant_id = ? AND quota_type = ? AND remaining_quota >= ?",
                (amount, now_ts, caller.tenant_id, from_quota, amount),
            )
            if cur.rowcount == 0:
                fresh = conn.execute(
                    "SELECT remaining_quota FROM tenant_quotas WHERE tenant_id = ? AND quota_type = ?",
                    (caller.tenant_id, from_quota),
                ).fetchone()
                return {
                    "transferred": False,
                    "from_quota": from_quota,
                    "to_quota": to_quota,
                    "from_remaining": int(fresh["remaining_quota"]) if fresh else 0,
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
            final_rows = conn.execute(
                "SELECT quota_type, remaining_quota FROM tenant_quotas "
                "WHERE tenant_id = ? AND quota_type IN (?, ?)",
                (caller.tenant_id, from_quota, to_quota),
            ).fetchall()
            final_map = {r["quota_type"]: int(r["remaining_quota"]) for r in final_rows}
            new_src = final_map.get(from_quota, 0)
            new_dst = final_map.get(to_quota, 0)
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
    """核销单次使用的风控应急放行令牌（并发下严格仅成功一次）。"""
    now_ts = int(caller.request_ts or int(time.time()))
    lock = tenant_write_lock(caller.tenant_id)
    with lock:
        with write_transaction(db_path) as conn:
            row = conn.execute(
                "SELECT token_id, tenant_id, purpose, used FROM override_tokens WHERE token_id = ? AND tenant_id = ?",
                (token_id, caller.tenant_id),
            ).fetchone()
            if not row:
                raise LookupError("Override token not found")

            # 条件核销：used = 0 作为 CAS 谓词，并发下只有一个请求能拿到 rowcount = 1
            cur = conn.execute(
                "UPDATE override_tokens SET used = 1, used_by = ?, used_at = ? "
                "WHERE token_id = ? AND tenant_id = ? AND used = 0",
                (caller.user_id, now_ts, token_id, caller.tenant_id),
            )
            if cur.rowcount == 0:
                return {
                    "redeemed": False,
                    "token_id": token_id,
                    "reason": "TOKEN_ALREADY_USED",
                }
            purpose = row["purpose"]
            conn.execute(
                "INSERT INTO audit_logs(tenant_id, actor_id, event_type, severity, amount_cents, masked_account, ts, payload_json) "
                "VALUES (?, ?, 'OVERRIDE_REDEEM', 'HIGH', 0, '****0000', ?, ?)",
                (
                    caller.tenant_id,
                    caller.user_id,
                    now_ts,
                    json.dumps({"token_id": token_id, "tx_ref": tx_ref[:256], "purpose": purpose}),
                ),
            )
    return {
        "redeemed": True,
        "token_id": token_id,
        "purpose": purpose,
        "tx_ref": tx_ref,
    }
