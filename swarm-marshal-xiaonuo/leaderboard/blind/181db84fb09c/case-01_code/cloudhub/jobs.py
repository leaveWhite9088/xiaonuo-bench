# -*- coding: utf-8 -*-
"""CloudHub jobs state machine (`cloudhub/jobs.py`).

Implements submit/get/claim/settle/fail/cancel/reap strictly against the
GLOBAL_CONTRACT (sections 1, 3, 4, 5, 6). All money is integer cents and all
time is integer Unix epoch seconds. No float rounding anywhere (penalties use
integer half-up).
"""
from __future__ import annotations

import time
import uuid
from .billing import ServiceError, estimate_cost_cents
from .db import TIER_DEFAULTS, db_session, get_conn, record_ledger

_VALID_GPU_TYPES = ("A10", "L40", "H100")
_VALID_PRIORITIES = ("NORMAL", "HIGH", "SPOT")

# SQL fragment for deterministic claim priority ordering: HIGH > NORMAL > SPOT.
_PRIORITY_ORDER_SQL = (
    "CASE priority WHEN 'HIGH' THEN 1 WHEN 'NORMAL' THEN 2 WHEN 'SPOT' THEN 3 ELSE 4 END ASC"
)


def _is_int(value) -> bool:
    """True only for real Python ints (bool is rejected explicitly)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _half_up_div(numerator: int, denominator: int) -> int:
    """Integer half-up rounding of numerator/denominator for non-negative values."""
    return (numerator * 2 + denominator) // (denominator * 2)


def _job_dict(row) -> dict:
    return {
        "job_id": row["job_id"],
        "tenant_id": row["tenant_id"],
        "status": row["status"],
        "gpu_type": row["gpu_type"],
        "priority": row["priority"],
        "peak_mode": row["peak_mode"] if "peak_mode" in row.keys() else "SUBMIT_TIME",
        "estimated_gpu_sec": int(row["estimated_gpu_sec"]),
        "actual_gpu_sec": int(row["actual_gpu_sec"]) if row["actual_gpu_sec"] is not None else None,
        "reserved_cents": int(row["reserved_cents"]),
        "final_charge_cents": int(row["final_charge_cents"]) if row["final_charge_cents"] is not None else None,
        "penalty_cents": int(row["penalty_cents"] or 0),
        "voucher_code": row["voucher_code"],
        "retry_count": int(row["retry_count"]),
        "max_retries": int(row["max_retries"]),
        "worker_node_id": row["worker_node_id"],
        "lease_until_epoch": int(row["lease_until_epoch"]) if row["lease_until_epoch"] is not None else None,
        "version": int(row["version"]),
    }


def _release_voucher(conn, voucher_code) -> None:
    """Release a bound-but-not-redeemed voucher so it can be reused."""
    if voucher_code:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
            (voucher_code,),
        )


def _org_member_ids(conn, root_id: str) -> list:
    """[root] + all tenants whose parent_tenant_id == root (contract §14.2)."""
    rows = conn.execute(
        "SELECT tenant_id FROM tenants WHERE parent_tenant_id = ?", (root_id,)
    ).fetchall()
    ids = [root_id]
    for r in rows:
        if r["tenant_id"] != root_id:
            ids.append(r["tenant_id"])
    return ids


def _org_inflight_sec(conn, member_ids: list) -> int:
    """Sum over members of (used_gpu_sec + QUEUED/RUNNING estimated_gpu_sec)."""
    if not member_ids:
        return 0
    ph = ",".join("?" for _ in member_ids)
    used = conn.execute(
        f"SELECT COALESCE(SUM(used_gpu_sec), 0) AS u FROM tenants WHERE tenant_id IN ({ph})",
        tuple(member_ids),
    ).fetchone()["u"]
    active = conn.execute(
        f"SELECT COALESCE(SUM(estimated_gpu_sec), 0) AS a FROM jobs "
        f"WHERE status IN ('QUEUED', 'RUNNING') AND tenant_id IN ({ph})",
        tuple(member_ids),
    ).fetchone()["a"]
    return int(used) + int(active)


def _try_credit(conn, t_row, shortfall: int, job_id: str, now_ep: int) -> bool:
    """Atomic §14.3 credit draw from the mother pool. Returns True on success,
    False when no mother exists or the draw would breach credit / mother balance.
    Caller is responsible for the 402 when False."""
    parent = t_row["parent_tenant_id"]
    if parent is None:
        return False
    if int(t_row["org_drawn_cents"]) + shortfall > int(t_row["credit_limit_cents"]):
        return False
    mother = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (parent,)).fetchone()
    if mother is None or int(mother["balance_cents"]) < shortfall:
        return False
    record_ledger(conn, parent, job_id, "ORG_TRANSFER_OUT", -shortfall, 0, now_ep)
    record_ledger(conn, t_row["tenant_id"], job_id, "ORG_TRANSFER_IN", shortfall, 0, now_ep)
    conn.execute(
        "UPDATE tenants SET org_drawn_cents = org_drawn_cents + ? WHERE tenant_id = ?",
        (shortfall, t_row["tenant_id"]),
    )
    return True


def submit_job(db_path: str, tenant_id: str, payload: dict) -> dict:
    # ---- Strict parameter validation (contract §8) ----
    if not isinstance(payload, dict):
        raise ServiceError(400, "INVALID_ARGUMENT", "Payload must be an object")

    gpu_type = payload.get("gpu_type")
    priority = payload.get("priority")
    est_sec = payload.get("estimated_gpu_sec")
    sub_ep = payload.get("submitted_epoch")

    if not isinstance(gpu_type, str) or gpu_type not in _VALID_GPU_TYPES:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid gpu_type")
    if not isinstance(priority, str) or priority not in _VALID_PRIORITIES:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid priority")
    if not _is_int(est_sec) or not (1 <= int(est_sec) <= 86400):
        raise ServiceError(400, "INVALID_ARGUMENT", "estimated_gpu_sec must be int in 1..86400")
    if not _is_int(sub_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "submitted_epoch is required and must be int")

    if "ttl_seconds" in payload and payload["ttl_seconds"] is not None:
        ttl_sec = payload["ttl_seconds"]
        if not _is_int(ttl_sec) or int(ttl_sec) < 1:
            raise ServiceError(400, "INVALID_ARGUMENT", "ttl_seconds must be int >= 1")
        ttl_sec = int(ttl_sec)
    else:
        ttl_sec = 600

    if "max_retries" in payload and payload["max_retries"] is not None:
        max_ret = payload["max_retries"]
        if not _is_int(max_ret) or not (0 <= int(max_ret) <= 5):
            raise ServiceError(400, "INVALID_ARGUMENT", "max_retries must be int in 0..5")
        max_ret = int(max_ret)
    else:
        max_ret = 1

    job_id = payload.get("job_id")
    if job_id is None:
        job_id = uuid.uuid4().hex[:12]
    elif not isinstance(job_id, str) or not job_id.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "job_id must be a non-empty string")
    job_id = job_id.strip()

    v_code = payload.get("voucher_code")
    if v_code is not None and not isinstance(v_code, str):
        raise ServiceError(400, "INVALID_ARGUMENT", "voucher_code must be a string")

    peak_mode = payload.get("peak_mode")
    if peak_mode is None:
        peak_mode = "SUBMIT_TIME"
    elif not isinstance(peak_mode, str) or peak_mode not in ("SUBMIT_TIME", "EXACT_WINDOW"):
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid peak_mode")

    est_sec = int(est_sec)
    sub_ep = int(sub_ep)

    # ---- Everything below runs inside ONE write transaction (BEGIN IMMEDIATE) ----
    with db_session(db_path) as conn:
        # Tenant must exist and be read with a fresh, in-transaction snapshot.
        t_row = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if not t_row:
            raise ServiceError(404, "NOT_FOUND", "Tenant not found")

        tier = t_row["tier"]
        if tier not in TIER_DEFAULTS:
            raise ServiceError(400, "INVALID_ARGUMENT", "Unknown tenant tier")
        max_conc = int(TIER_DEFAULTS[tier]["max_concurrent"])

        # Active job count and reserved GPU-seconds (QUEUED + RUNNING).
        act = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_gpu_sec), 0) AS r_sec "
            "FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')",
            (tenant_id,),
        ).fetchone()
        active_cnt = int(act["cnt"])
        reserved_sec = int(act["r_sec"])

        if active_cnt >= max_conc:
            raise ServiceError(409, "CONCURRENCY_LIMIT_EXCEEDED", "Too many active jobs")
        if int(t_row["used_gpu_sec"]) + reserved_sec + est_sec > int(t_row["quota_gpu_sec"]):
            raise ServiceError(409, "QUOTA_EXCEEDED", "GPU quota exceeded")

        # Duplicate job_id guard (per-tenant global uniqueness in jobs).
        dup = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if dup:
            raise ServiceError(409, "ALREADY_EXISTS", "job_id already exists")

        # §14.2 organization-level shared GPU quota ceiling.
        root_id = t_row["parent_tenant_id"] if t_row["parent_tenant_id"] is not None else tenant_id
        if root_id == tenant_id:
            root_quota = int(t_row["quota_gpu_sec"])
        else:
            root_row = conn.execute(
                "SELECT quota_gpu_sec FROM tenants WHERE tenant_id = ?", (root_id,)
            ).fetchone()
            root_quota = int(root_row["quota_gpu_sec"]) if root_row else int(t_row["quota_gpu_sec"])
        member_ids = _org_member_ids(conn, root_id)
        if _org_inflight_sec(conn, member_ids) + est_sec > root_quota:
            raise ServiceError(409, "QUOTA_EXCEEDED", "Organization GPU quota exceeded")

        # Pricing (pure function; honors peak_mode, §13 for EXACT_WINDOW).
        pre_cents = estimate_cost_cents(gpu_type, est_sec, tier, priority, sub_ep, peak_mode)

        # Voucher validation & binding (contract §5).
        disc_cents = 0
        if v_code is not None:
            v = conn.execute("SELECT * FROM vouchers WHERE code = ?", (v_code,)).fetchone()
            if not v:
                raise ServiceError(404, "NOT_FOUND", "Voucher not found")
            if v["tenant_id"] != tenant_id:
                raise ServiceError(403, "TENANT_FORBIDDEN", "Voucher belongs to another tenant")
            if int(v["redeemed"]) != 0 or v["bound_job_id"] is not None:
                raise ServiceError(409, "VOUCHER_ALREADY_USED", "Voucher already used")
            if sub_ep > int(v["expires_at_epoch"]):
                raise ServiceError(400, "VOUCHER_EXPIRED", "Voucher expired")
            if pre_cents < int(v["min_spend_cents"]):
                raise ServiceError(400, "VOUCHER_MIN_SPEND_NOT_MET", "Minimum spend not met")
            disc_cents = min(int(v["discount_cents"]), pre_cents)
            conn.execute("UPDATE vouchers SET bound_job_id = ? WHERE code = ?", (job_id, v_code))

        reserved = pre_cents - disc_cents

        # §14.3 atomic credit draw: cover any shortfall from the mother pool.
        if int(t_row["balance_cents"]) < reserved:
            shortfall = reserved - int(t_row["balance_cents"])
            if not _try_credit(conn, t_row, shortfall, job_id, sub_ep):
                raise ServiceError(402, "INSUFFICIENT_BALANCE", "Insufficient available balance")

        # Reserve escrow and insert the job atomically.
        record_ledger(conn, tenant_id, job_id, "RESERVE", -reserved, reserved, sub_ep)
        ttl_until = sub_ep + ttl_sec
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, tenant_id, status, gpu_type, priority, estimated_gpu_sec,
                pre_voucher_cents, discount_cents, reserved_cents, voucher_code,
                submitted_epoch, ttl_until_epoch, max_retries, retry_count, version, peak_mode
            ) VALUES (?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)
            """,
            (
                job_id,
                tenant_id,
                gpu_type,
                priority,
                est_sec,
                pre_cents,
                disc_cents,
                reserved,
                v_code,
                sub_ep,
                ttl_until,
                max_ret,
                peak_mode,
            ),
        )

    return {
        "job_id": job_id,
        "tenant_id": tenant_id,
        "status": "QUEUED",
        "gpu_type": gpu_type,
        "priority": priority,
        "estimated_gpu_sec": est_sec,
        "reserved_cents": reserved,
        "pre_voucher_cents": pre_cents,
        "discount_cents": disc_cents,
        "submitted_epoch": sub_ep,
        "ttl_until_epoch": ttl_until,
        "max_retries": max_ret,
        "retry_count": 0,
        "peak_mode": peak_mode,
    }


def get_job(db_path: str, tenant_id: str, job_id: str) -> dict:
    conn = get_conn(db_path)
    try:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if row["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden job access")
    return _job_dict(row)


def claim_job(db_path: str, payload: dict) -> dict:
    node_id = payload.get("worker_node_id")
    now_ep = payload.get("now_epoch")
    lease_sec = payload.get("lease_seconds", 60)

    if not isinstance(node_id, str) or not node_id.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "worker_node_id required")
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch is required and must be int")
    if not _is_int(lease_sec) or int(lease_sec) < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "lease_seconds must be int >= 1")
    node_id = node_id.strip()
    now_ep = int(now_ep)
    lease_sec = int(lease_sec)

    with db_session(db_path) as conn:
        row = conn.execute(
            f"""
            SELECT * FROM jobs
            WHERE status = 'QUEUED' AND ttl_until_epoch >= ?
            ORDER BY {_PRIORITY_ORDER_SQL}, submitted_epoch ASC, job_id ASC
            LIMIT 1
            """,
            (now_ep,),
        ).fetchone()
        if not row:
            return {"job": None}
        lease_until = now_ep + lease_sec
        conn.execute(
            """
            UPDATE jobs
            SET status = 'RUNNING', worker_node_id = ?, lease_until_epoch = ?,
                version = version + 1
            WHERE job_id = ? AND status = 'QUEUED'
            """,
            (node_id, lease_until, row["job_id"]),
        )
        updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
        return {"job": _job_dict(updated)}


def settle_job(db_path: str, tenant_id: str, job_id: str, payload: dict) -> dict:
    actual_sec = payload.get("actual_gpu_sec")
    now_raw = payload.get("now_epoch")
    if not _is_int(actual_sec) or int(actual_sec) < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "actual_gpu_sec must be int >= 1")
    if now_raw is not None and not _is_int(now_raw):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be int")
    actual_sec = int(actual_sec)
    now_ep = int(now_raw) if now_raw is not None else int(time.time())

    with db_session(db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            raise ServiceError(404, "NOT_FOUND", "Job not found")
        if job["tenant_id"] != tenant_id:
            raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
        if job["status"] != "RUNNING":
            raise ServiceError(409, "INVALID_STATE_TRANSITION", f"Cannot settle from {job['status']}")

        t_row = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()

        est_sec = int(job["estimated_gpu_sec"])
        # Integer floor cap at 120% (never float).
        billable_sec = min(actual_sec, est_sec * 120 // 100)
        actual_pre = estimate_cost_cents(
            job["gpu_type"], billable_sec, t_row["tier"], job["priority"],
            int(job["submitted_epoch"]),
            (job["peak_mode"] if "peak_mode" in job.keys() else None) or "SUBMIT_TIME",
        )

        # Re-validate voucher min_spend against the real amount due (contract §5).
        disc = 0
        voucher_redeemable = False
        if job["voucher_code"]:
            v = conn.execute("SELECT * FROM vouchers WHERE code = ?", (job["voucher_code"],)).fetchone()
            if v is not None and actual_pre >= int(v["min_spend_cents"]):
                disc = min(int(job["discount_cents"]), actual_pre)
                voucher_redeemable = True
            else:
                # Discount no longer applies -> release binding, do not redeem.
                _release_voucher(conn, job["voucher_code"])

        final_charge = actual_pre - disc
        reserved = int(job["reserved_cents"])

        refunded = 0
        extra = 0
        if final_charge <= reserved:
            refunded = reserved - final_charge
            record_ledger(conn, tenant_id, job_id, "SETTLE", 0, -final_charge, now_ep)
            if refunded > 0:
                record_ledger(conn, tenant_id, job_id, "REFUND_UNUSED", refunded, -refunded, now_ep)
        else:
            extra = final_charge - reserved
            if int(t_row["balance_cents"]) < extra:
                shortfall = extra - int(t_row["balance_cents"])
                if not _try_credit(conn, t_row, shortfall, job_id, now_ep):
                    raise ServiceError(
                        402, "INSUFFICIENT_BALANCE_FOR_OVERRUN",
                        "Insufficient balance for overrun",
                    )
            record_ledger(conn, tenant_id, job_id, "SETTLE", -extra, -reserved, now_ep)

        if voucher_redeemable:
            conn.execute("UPDATE vouchers SET redeemed = 1 WHERE code = ?", (job["voucher_code"],))

        conn.execute(
            "UPDATE tenants SET used_gpu_sec = used_gpu_sec + ? WHERE tenant_id = ?",
            (actual_sec, tenant_id),
        )
        conn.execute(
            """
            UPDATE jobs
            SET status = 'SUCCEEDED', actual_gpu_sec = ?, billable_gpu_sec = ?,
                final_charge_cents = ?, version = version + 1
            WHERE job_id = ?
            """,
            (actual_sec, billable_sec, final_charge, job_id),
        )
        after_t = conn.execute(
            "SELECT balance_cents, frozen_cents FROM tenants WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        return {
            "job_id": job_id,
            "status": "SUCCEEDED",
            "actual_gpu_sec": actual_sec,
            "billable_gpu_sec": billable_sec,
            "pre_voucher_cents": actual_pre,
            "reserved_cents": reserved,
            "final_charge_cents": final_charge,
            "refunded_cents": refunded,
            "extra_charged_cents": extra,
            "balance_cents": int(after_t["balance_cents"]),
            "frozen_cents": int(after_t["frozen_cents"]),
        }


def fail_job(db_path: str, tenant_id: str, job_id: str, payload: dict) -> dict:
    reason = str(payload.get("reason") or "worker_error")
    now_raw = payload.get("now_epoch")
    if now_raw is not None and not _is_int(now_raw):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be int")
    now_ep = int(now_raw) if now_raw is not None else int(time.time())

    with db_session(db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            raise ServiceError(404, "NOT_FOUND", "Job not found")
        if job["tenant_id"] != tenant_id:
            raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
        if job["status"] != "RUNNING":
            raise ServiceError(409, "INVALID_STATE_TRANSITION", "Only RUNNING jobs can fail")

        reserved = int(job["reserved_cents"])
        bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", reserved, -reserved, now_ep)
        _release_voucher(conn, job["voucher_code"])
        conn.execute(
            "UPDATE jobs SET status = 'FAILED', failure_reason = ?, version = version + 1 WHERE job_id = ?",
            (reason, job_id),
        )
        return {
            "job_id": job_id,
            "status": "FAILED",
            "refunded_cents": reserved,
            "balance_cents": bal,
            "frozen_cents": frz,
        }


def cancel_job(db_path: str, tenant_id: str, job_id: str, payload: dict) -> dict:
    now_raw = payload.get("now_epoch")
    if now_raw is not None and not _is_int(now_raw):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be int")
    now_ep = int(now_raw) if now_raw is not None else int(time.time())

    with db_session(db_path) as conn:
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not job:
            raise ServiceError(404, "NOT_FOUND", "Job not found")
        if job["tenant_id"] != tenant_id:
            raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
        if job["status"] not in ("QUEUED", "RUNNING"):
            raise ServiceError(409, "INVALID_STATE_TRANSITION", "Job already terminal")

        reserved = int(job["reserved_cents"])

        if job["status"] == "QUEUED":
            penalty = 0
            refund = reserved
            bal, frz = record_ledger(
                conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep
            )
        else:
            # RUNNING: penalty = round_half_up(reserved * 10%); two balanced entries.
            penalty = _half_up_div(reserved * 10, 100)
            refund = reserved - penalty
            record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep)
            bal, frz = record_ledger(
                conn, tenant_id, job_id, "CANCEL_PENALTY", 0, -penalty, now_ep
            )

        _release_voucher(conn, job["voucher_code"])
        conn.execute(
            "UPDATE jobs SET status = 'CANCELLED', penalty_cents = ?, version = version + 1 WHERE job_id = ?",
            (penalty, job_id),
        )
        return {
            "job_id": job_id,
            "status": "CANCELLED",
            "penalty_cents": penalty,
            "refunded_cents": refund,
            "balance_cents": bal,
            "frozen_cents": frz,
        }


def reap_jobs(db_path: str, payload: dict) -> dict:
    now_ep = payload.get("now_epoch")
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch is required and must be int")
    now_ep = int(now_ep)

    exp_cnt = 0
    req_cnt = 0
    fail_cnt = 0

    with db_session(db_path) as conn:
        # QUEUED with expired TTL -> release escrow, EXPIRED, release voucher.
        q_rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'QUEUED' AND ttl_until_epoch < ?",
            (now_ep,),
        ).fetchall()
        for r in q_rows:
            res = int(r["reserved_cents"])
            if res:
                record_ledger(conn, r["tenant_id"], r["job_id"], "CANCEL_RELEASE", res, -res, now_ep)
            _release_voucher(conn, r["voucher_code"])
            conn.execute(
                "UPDATE jobs SET status = 'EXPIRED', version = version + 1 WHERE job_id = ?",
                (r["job_id"],),
            )
            exp_cnt += 1

        # RUNNING with expired lease -> retry (keep escrow) or fail (release escrow).
        r_rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'RUNNING' AND lease_until_epoch < ?",
            (now_ep,),
        ).fetchall()
        for r in r_rows:
            res = int(r["reserved_cents"])
            if int(r["retry_count"]) < int(r["max_retries"]):
                # Retry: keep frozen escrow untouched (no settlement).
                new_ttl = max(int(r["ttl_until_epoch"]), now_ep + 300)
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'QUEUED', retry_count = retry_count + 1,
                        worker_node_id = NULL, lease_until_epoch = NULL,
                        ttl_until_epoch = ?, version = version + 1
                    WHERE job_id = ?
                    """,
                    (new_ttl, r["job_id"]),
                )
                req_cnt += 1
            else:
                # Retries exhausted: release escrow, FAILED, release voucher.
                if res:
                    record_ledger(conn, r["tenant_id"], r["job_id"], "CANCEL_RELEASE", res, -res, now_ep)
                _release_voucher(conn, r["voucher_code"])
                conn.execute(
                    "UPDATE jobs SET status = 'FAILED', version = version + 1 WHERE job_id = ?",
                    (r["job_id"],),
                )
                fail_cnt += 1

    return {"expired_count": exp_cnt, "requeued_count": req_cnt, "failed_count": fail_cnt}


def preempt_job(db_path: str, payload: dict) -> dict:
    """High-priority preemption/eviction (contract §12). Admin-only.

    Evicts a SPOT RUNNING job, refunds its full escrow, pays a 15% compensation
    (min 1 cent), then hands the freed slot to the oldest queued HIGH job.
    """
    if not isinstance(payload, dict):
        raise ServiceError(400, "INVALID_ARGUMENT", "Payload must be an object")

    node_id = payload.get("worker_node_id")
    now_ep = payload.get("now_epoch")
    lease_raw = payload.get("lease_seconds", 60)
    evict_job_id = payload.get("evict_job_id")

    if not isinstance(node_id, str) or not node_id.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "worker_node_id required")
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch is required and must be int")
    if lease_raw is None:
        lease_raw = 60
    if not _is_int(lease_raw) or int(lease_raw) < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "lease_seconds must be int >= 1")
    if evict_job_id is not None and not isinstance(evict_job_id, str):
        raise ServiceError(400, "INVALID_ARGUMENT", "evict_job_id must be a string")

    node_id = node_id.strip()
    now_ep = int(now_ep)
    lease_sec = int(lease_raw)

    with db_session(db_path) as conn:
        # 1. Target HIGH: oldest queued, unexpired.
        target = conn.execute(
            "SELECT * FROM jobs WHERE status = 'QUEUED' AND priority = 'HIGH' "
            "AND ? <= ttl_until_epoch ORDER BY submitted_epoch ASC, job_id ASC LIMIT 1",
            (now_ep,),
        ).fetchone()
        if not target:
            raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No queued HIGH job to promote")

        # 2. Victim: specified or newest RUNNING SPOT.
        if evict_job_id is not None:
            victim = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (evict_job_id,)).fetchone()
            if not victim:
                raise ServiceError(404, "NOT_FOUND", "evict_job_id not found")
            if victim["status"] != "RUNNING" or victim["priority"] != "SPOT":
                raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "Victim not a RUNNING SPOT job")
        else:
            victim = conn.execute(
                "SELECT * FROM jobs WHERE status = 'RUNNING' AND priority = 'SPOT' "
                "ORDER BY submitted_epoch DESC, job_id DESC LIMIT 1"
            ).fetchone()
            if not victim:
                raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No RUNNING SPOT job to evict")

        # 3. Evict the SPOT victim: refund escrow, release voucher, pay compensation.
        reserved = int(victim["reserved_cents"])
        refunded = 0
        if reserved > 0:
            record_ledger(
                conn, victim["tenant_id"], victim["job_id"],
                "PREEMPT_RELEASE", reserved, -reserved, now_ep,
            )
            refunded = reserved
        _release_voucher(conn, victim["voucher_code"])

        base = reserved if reserved > 0 else int(victim["pre_voucher_cents"])
        comp = (2 * base * 15 + 100) // (2 * 100)
        comp = max(comp, 1)
        record_ledger(
            conn, victim["tenant_id"], victim["job_id"],
            "PREEMPT_COMPENSATION", comp, 0, now_ep,
        )
        conn.execute(
            "UPDATE jobs SET status = 'PREEMPTED', worker_node_id = NULL, "
            "lease_until_epoch = NULL, version = version + 1 WHERE job_id = ?",
            (victim["job_id"],),
        )

        # 4. Hand the slot to the target HIGH job.
        lease_until = now_ep + lease_sec
        conn.execute(
            "UPDATE jobs SET status = 'RUNNING', worker_node_id = ?, "
            "lease_until_epoch = ?, version = version + 1 "
            "WHERE job_id = ? AND status = 'QUEUED'",
            (node_id, lease_until, target["job_id"]),
        )
        claimed = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (target["job_id"],)).fetchone()

        return {
            "evicted_job_id": victim["job_id"],
            "evicted_tenant_id": victim["tenant_id"],
            "refunded_cents": refunded,
            "compensation_cents": comp,
            "claimed_job": _job_dict(claimed),
        }

