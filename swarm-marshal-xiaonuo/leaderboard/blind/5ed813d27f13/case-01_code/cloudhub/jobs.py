# -*- coding: utf-8 -*-
"""CloudHub job state machine & scheduler (`cloudhub/jobs.py`).

Combines the Task #T2 atomicity refactor with Task #T6 phase-2 additions:

- Every write path performs ALL reads + validations + writes inside a single
  ``BEGIN IMMEDIATE`` transaction (``*_tx(conn, ...)`` variants), eliminating
  TOCTOU races. Read helpers are still exposed via ``*(db_path, ...)`` wrappers.
- Strict argument type validation happens BEFORE entering the transaction.
- ``peak_mode`` (``SUBMIT_TIME`` / ``EXACT_WINDOW``) is persisted and used at
  both submit-time estimation and settle-time recomputation.
- Organization-level shared GPU quota is enforced over the whole org tree.
- Child-account shortfalls are atomically bridged from the parent credit pool
  (``ORG_TRANSFER_OUT`` / ``ORG_TRANSFER_IN``), never reversed on refunds.
- ``preempt_job`` performs high-priority preemption of a SPOT victim with a 15%
  compensation subsidy.
"""
from __future__ import annotations

import time
import uuid
from fractions import Fraction

from .billing import ServiceError, estimate_cost_cents, round_half_up
from .db import (
    TIER_DEFAULTS,
    db_session,
    record_ledger,
    require_int,
    require_nonempty_str,
)

_VALID_GPU_TYPES = {"A10", "L40", "H100"}
_VALID_PRIORITIES = {"NORMAL", "HIGH", "SPOT"}
_VALID_PEAK_MODES = {"SUBMIT_TIME", "EXACT_WINDOW"}
_VALID_STATUS_TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "PREEMPTED"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _resolve_now(payload: dict, default_now_epoch: int | None) -> int:
    """Resolve ``now_epoch`` strictly: payload -> default -> wall clock."""
    now = payload.get("now_epoch")
    if now is not None:
        return require_int(now, "now_epoch", min_val=0)
    if default_now_epoch is not None:
        return require_int(default_now_epoch, "default_now_epoch", min_val=0)
    return int(time.time())


def _resolve_peak_mode(payload: dict) -> str:
    """Parse optional ``peak_mode``; ``None`` defaults to ``SUBMIT_TIME``."""
    raw = payload.get("peak_mode")
    if raw is None:
        return "SUBMIT_TIME"
    if not isinstance(raw, str) or raw not in _VALID_PEAK_MODES:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported peak_mode: {raw!r}")
    return raw


def _job_dict(row) -> dict:
    """Serialize a jobs row guaranteeing every GET /jobs field is present."""
    return {
        "job_id": row["job_id"],
        "tenant_id": row["tenant_id"],
        "status": row["status"],
        "gpu_type": row["gpu_type"],
        "priority": row["priority"],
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
        "peak_mode": (row["peak_mode"] or "SUBMIT_TIME"),
    }


def _org_quota_violation(conn, root_id: str, est_sec: int) -> bool:
    """Return True if adding ``est_sec`` would exceed the org root's quota."""
    root_row = conn.execute(
        "SELECT quota_gpu_sec FROM tenants WHERE tenant_id = ?", (root_id,)
    ).fetchone()
    if root_row is None:
        return False
    used = conn.execute(
        "SELECT COALESCE(SUM(used_gpu_sec), 0) AS u FROM tenants "
        "WHERE tenant_id = ? OR parent_tenant_id = ?",
        (root_id, root_id),
    ).fetchone()
    res = conn.execute(
        """
        SELECT COALESCE(SUM(estimated_gpu_sec), 0) AS r
          FROM jobs
         WHERE status IN ('QUEUED', 'RUNNING')
           AND tenant_id IN (
               SELECT tenant_id FROM tenants
                WHERE tenant_id = ? OR parent_tenant_id = ?
           )
        """,
        (root_id, root_id),
    ).fetchone()
    org_total = int(used["u"]) + int(res["r"])
    return org_total + est_sec > int(root_row["quota_gpu_sec"])


def _bridge_shortfall(
    conn,
    t_row,
    job_id: str,
    shortfall: int,
    now_ep: int,
    err_code: str,
) -> None:
    """Atomically cover a child-account shortfall from the parent credit pool.

    Raises ``ServiceError(402, err_code)`` if the child has no parent, the
    credit limit would be exceeded, or the parent lacks available balance.
    """
    parent = t_row["parent_tenant_id"]
    if not parent:
        raise ServiceError(402, err_code, "Insufficient available balance")
    p_row = conn.execute(
        "SELECT * FROM tenants WHERE tenant_id = ?", (parent,)
    ).fetchone()
    if p_row is None:
        raise ServiceError(402, err_code, "Parent tenant not found")
    if int(t_row["org_drawn_cents"]) + shortfall > int(t_row["credit_limit_cents"]):
        raise ServiceError(402, err_code, "Organization credit limit exceeded")
    if int(p_row["balance_cents"]) < shortfall:
        raise ServiceError(402, err_code, "Parent balance insufficient")
    record_ledger(conn, parent, job_id, "ORG_TRANSFER_OUT", -shortfall, 0, now_ep)
    record_ledger(conn, t_row["tenant_id"], job_id, "ORG_TRANSFER_IN", shortfall, 0, now_ep)
    conn.execute(
        "UPDATE tenants SET org_drawn_cents = org_drawn_cents + ? WHERE tenant_id = ?",
        (shortfall, t_row["tenant_id"]),
    )


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------
def submit_job_tx(conn, tenant_id: str, payload: dict, default_now_epoch: int | None = None) -> dict:
    """Validate + reserve + persist a new job inside the caller's transaction."""
    # ---- Strict validation (before any DB access) ----
    tenant_id = require_nonempty_str(tenant_id, "tenant_id")

    raw_job_id = payload.get("job_id")
    if raw_job_id is None:
        job_id = uuid.uuid4().hex[:12]
    else:
        job_id = require_nonempty_str(raw_job_id, "job_id")

    gpu_type = require_nonempty_str(payload.get("gpu_type"), "gpu_type")
    if gpu_type not in _VALID_GPU_TYPES:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported gpu_type: {gpu_type!r}")

    priority = require_nonempty_str(payload.get("priority"), "priority")
    if priority not in _VALID_PRIORITIES:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported priority: {priority!r}")

    est_sec = require_int(payload.get("estimated_gpu_sec"), "estimated_gpu_sec", min_val=1, max_val=86400)
    sub_ep = require_int(payload.get("submitted_epoch"), "submitted_epoch", min_val=0)

    ttl_raw = payload.get("ttl_seconds")
    ttl_sec = 600 if ttl_raw is None else require_int(ttl_raw, "ttl_seconds", min_val=1)

    mr_raw = payload.get("max_retries")
    max_ret = 1 if mr_raw is None else require_int(mr_raw, "max_retries", min_val=0, max_val=5)

    v_code = payload.get("voucher_code")
    if v_code is not None:
        v_code = require_nonempty_str(v_code, "voucher_code")

    peak_mode = _resolve_peak_mode(payload)

    # ---- Single atomic transaction body ----
    t_row = conn.execute(
        "SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)
    ).fetchone()
    if t_row is None:
        raise ServiceError(404, "NOT_FOUND", "Tenant not found")

    dup = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if dup is not None:
        raise ServiceError(409, "ALREADY_EXISTS", "job_id already exists")

    act = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_gpu_sec), 0) AS r_sec "
        "FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')",
        (tenant_id,),
    ).fetchone()

    tier = t_row["tier"]
    max_conc = int(TIER_DEFAULTS[tier]["max_concurrent"])
    if int(act["cnt"]) >= max_conc:
        raise ServiceError(409, "CONCURRENCY_LIMIT_EXCEEDED", "Too many active jobs")

    if int(t_row["used_gpu_sec"]) + int(act["r_sec"]) + est_sec > int(t_row["quota_gpu_sec"]):
        raise ServiceError(409, "QUOTA_EXCEEDED", "Monthly GPU quota exceeded")

    # Organization-level shared quota hard constraint.
    org_root_id = t_row["parent_tenant_id"] or tenant_id
    if _org_quota_violation(conn, org_root_id, est_sec):
        raise ServiceError(409, "QUOTA_EXCEEDED", "Organization GPU quota exceeded")

    pre_cents = estimate_cost_cents(gpu_type, est_sec, tier, priority, sub_ep, peak_mode=peak_mode)
    disc_cents = 0

    if v_code is not None:
        v = conn.execute("SELECT * FROM vouchers WHERE code = ?", (v_code,)).fetchone()
        if v is None:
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
    cur_bal = int(t_row["balance_cents"])
    if cur_bal < reserved:
        shortfall = reserved - cur_bal
        _bridge_shortfall(conn, t_row, job_id, shortfall, sub_ep, "INSUFFICIENT_BALANCE")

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


def submit_job(db_path: str, tenant_id: str, payload: dict, default_now_epoch: int | None = None) -> dict:
    with db_session(db_path, immediate=True) as conn:
        return submit_job_tx(conn, tenant_id, payload, default_now_epoch)


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------
def get_job(db_path: str, tenant_id: str, job_id: str) -> dict:
    tenant_id = require_nonempty_str(tenant_id, "tenant_id")
    job_id = require_nonempty_str(job_id, "job_id")
    with db_session(db_path, immediate=True) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "NOT_FOUND", "Job not found")
        if row["tenant_id"] != tenant_id:
            raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden job access")
        return _job_dict(row)


# ---------------------------------------------------------------------------
# claim
# ---------------------------------------------------------------------------
def claim_job(db_path: str, payload: dict) -> dict:
    node_id = require_nonempty_str(payload.get("worker_node_id"), "worker_node_id")
    now_ep = require_int(payload.get("now_epoch"), "now_epoch", min_val=0)
    lease_raw = payload.get("lease_seconds")
    lease_sec = 60 if lease_raw is None else require_int(lease_raw, "lease_seconds", min_val=1)

    with db_session(db_path, immediate=True) as conn:
        row = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'QUEUED' AND ttl_until_epoch >= ?
            ORDER BY
                CASE priority WHEN 'HIGH' THEN 1 WHEN 'NORMAL' THEN 2 ELSE 3 END ASC,
                submitted_epoch ASC,
                job_id ASC
            LIMIT 1
            """,
            (now_ep,),
        ).fetchone()
        if row is None:
            return {"job": None}
        lease_until = now_ep + lease_sec
        conn.execute(
            """
            UPDATE jobs
            SET status = 'RUNNING', worker_node_id = ?, lease_until_epoch = ?, version = version + 1
            WHERE job_id = ?
            """,
            (node_id, lease_until, row["job_id"]),
        )
        updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
        return {"job": _job_dict(updated)}


# ---------------------------------------------------------------------------
# settle
# ---------------------------------------------------------------------------
def settle_job_tx(
    conn, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    tenant_id = require_nonempty_str(tenant_id, "tenant_id")
    job_id = require_nonempty_str(job_id, "job_id")
    actual_sec = require_int(payload.get("actual_gpu_sec"), "actual_gpu_sec", min_val=1)
    now_ep = _resolve_now(payload, default_now_epoch)

    job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if job is None:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if job["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
    if job["status"] != "RUNNING":
        raise ServiceError(409, "INVALID_STATE_TRANSITION", f"Cannot settle from {job['status']}")

    t_row = conn.execute(
        "SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)
    ).fetchone()

    peak_mode = job["peak_mode"] or "SUBMIT_TIME"
    est_sec = int(job["estimated_gpu_sec"])
    billable_sec = min(actual_sec, (est_sec * 6) // 5)
    actual_pre = estimate_cost_cents(
        job["gpu_type"], billable_sec, t_row["tier"], job["priority"],
        int(job["submitted_epoch"]), peak_mode=peak_mode,
    )

    # Voucher min-spend re-validation against the recomputed pre-voucher amount.
    disc = 0
    if job["voucher_code"]:
        v = conn.execute(
            "SELECT * FROM vouchers WHERE code = ?", (job["voucher_code"],)
        ).fetchone()
        if v is not None:
            if actual_pre < int(v["min_spend_cents"]):
                disc = 0
            else:
                disc = min(int(v["discount_cents"]), actual_pre)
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
        cur_bal = int(t_row["balance_cents"])
        if cur_bal < extra:
            shortfall = extra - cur_bal
            _bridge_shortfall(
                conn, t_row, job_id, shortfall, now_ep,
                "INSUFFICIENT_BALANCE_FOR_OVERRUN",
            )
        record_ledger(conn, tenant_id, job_id, "SETTLE", -extra, -reserved, now_ep)

    if job["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET redeemed = 1 WHERE code = ?", (job["voucher_code"],)
        )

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
        "reserved_cents": reserved,
        "final_charge_cents": final_charge,
        "refunded_cents": refunded,
        "extra_charged_cents": extra,
        "balance_cents": int(after_t["balance_cents"]),
        "frozen_cents": int(after_t["frozen_cents"]),
        "peak_mode": peak_mode,
    }


def settle_job(
    db_path: str, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    with db_session(db_path, immediate=True) as conn:
        return settle_job_tx(conn, tenant_id, job_id, payload, default_now_epoch)


# ---------------------------------------------------------------------------
# fail
# ---------------------------------------------------------------------------
def fail_job_tx(
    conn, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    tenant_id = require_nonempty_str(tenant_id, "tenant_id")
    job_id = require_nonempty_str(job_id, "job_id")
    reason = payload.get("reason") or "worker_error"
    if not isinstance(reason, str):
        reason = str(reason)
    now_ep = _resolve_now(payload, default_now_epoch)

    job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if job is None:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if job["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
    if job["status"] != "RUNNING":
        raise ServiceError(409, "INVALID_STATE_TRANSITION", "Only RUNNING jobs can fail")

    reserved = int(job["reserved_cents"])
    # Refund stays in child available balance; never reverses org_drawn_cents.
    bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", reserved, -reserved, now_ep)
    if job["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
            (job["voucher_code"],),
        )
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


def fail_job(
    db_path: str, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    with db_session(db_path, immediate=True) as conn:
        return fail_job_tx(conn, tenant_id, job_id, payload, default_now_epoch)


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------
def cancel_job_tx(
    conn, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    tenant_id = require_nonempty_str(tenant_id, "tenant_id")
    job_id = require_nonempty_str(job_id, "job_id")
    now_ep = _resolve_now(payload, default_now_epoch)

    job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if job is None:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if job["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
    if job["status"] not in ("QUEUED", "RUNNING"):
        raise ServiceError(409, "INVALID_STATE_TRANSITION", "Job already terminal")

    reserved = int(job["reserved_cents"])
    # Refunds stay in child available balance; never reverses org_drawn_cents.
    if job["status"] == "QUEUED":
        penalty = 0
        refund = reserved
        bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep)
    else:
        penalty = round_half_up(Fraction(reserved, 10))
        if penalty > 0:
            record_ledger(conn, tenant_id, job_id, "CANCEL_PENALTY", 0, -penalty, now_ep)
        refund = reserved - penalty
        if refund > 0:
            bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep)
        else:
            after = conn.execute(
                "SELECT balance_cents, frozen_cents FROM tenants WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
            bal, frz = int(after["balance_cents"]), int(after["frozen_cents"])

    if job["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
            (job["voucher_code"],),
        )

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


def cancel_job(
    db_path: str, tenant_id: str, job_id: str, payload: dict, default_now_epoch: int | None = None
) -> dict:
    with db_session(db_path, immediate=True) as conn:
        return cancel_job_tx(conn, tenant_id, job_id, payload, default_now_epoch)


# ---------------------------------------------------------------------------
# reap
# ---------------------------------------------------------------------------
def reap_jobs(db_path: str, payload: dict) -> dict:
    now_ep = require_int(payload.get("now_epoch"), "now_epoch", min_val=0)
    exp_cnt = 0
    req_cnt = 0
    fail_cnt = 0

    with db_session(db_path, immediate=True) as conn:
        q_rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'QUEUED' AND ttl_until_epoch < ?",
            (now_ep,),
        ).fetchall()
        for r in q_rows:
            res = int(r["reserved_cents"])
            record_ledger(conn, r["tenant_id"], r["job_id"], "CANCEL_RELEASE", res, -res, now_ep)
            if r["voucher_code"]:
                conn.execute(
                    "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
                    (r["voucher_code"],),
                )
            conn.execute(
                "UPDATE jobs SET status = 'EXPIRED', version = version + 1 WHERE job_id = ?",
                (r["job_id"],),
            )
            exp_cnt += 1

        r_rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'RUNNING' AND lease_until_epoch < ?",
            (now_ep,),
        ).fetchall()
        for r in r_rows:
            if int(r["retry_count"]) < int(r["max_retries"]):
                # Requeue: keep escrow frozen AND keep voucher bound (no money/voucher moves).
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
                res = int(r["reserved_cents"])
                record_ledger(conn, r["tenant_id"], r["job_id"], "CANCEL_RELEASE", res, -res, now_ep)
                if r["voucher_code"]:
                    conn.execute(
                        "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
                        (r["voucher_code"],),
                    )
                conn.execute(
                    "UPDATE jobs SET status = 'FAILED', version = version + 1 WHERE job_id = ?",
                    (r["job_id"],),
                )
                fail_cnt += 1

    return {"expired_count": exp_cnt, "requeued_count": req_cnt, "failed_count": fail_cnt}


# ---------------------------------------------------------------------------
# preempt (high-priority preemption + SPOT compensation subsidy)
# ---------------------------------------------------------------------------
def preempt_job(db_path: str, payload: dict) -> dict:
    node_id = require_nonempty_str(payload.get("worker_node_id"), "worker_node_id")
    now_ep = require_int(payload.get("now_epoch"), "now_epoch", min_val=0)
    lease_raw = payload.get("lease_seconds")
    lease_sec = 60 if lease_raw is None else require_int(lease_raw, "lease_seconds", min_val=1)
    evict_raw = payload.get("evict_job_id")
    evict_job_id = None if evict_raw is None else require_nonempty_str(evict_raw, "evict_job_id")

    with db_session(db_path, immediate=True) as conn:
        high = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'QUEUED' AND priority = 'HIGH' AND ttl_until_epoch >= ?
            ORDER BY submitted_epoch ASC, job_id ASC
            LIMIT 1
            """,
            (now_ep,),
        ).fetchone()
        if high is None:
            raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No QUEUED HIGH job available")

        if evict_job_id is not None:
            victim = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (evict_job_id,)
            ).fetchone()
            if victim is None:
                raise ServiceError(404, "NOT_FOUND", "evict_job_id not found")
            if victim["status"] != "RUNNING" or victim["priority"] != "SPOT":
                raise ServiceError(
                    409, "PREEMPTION_NOT_APPLICABLE", "Evict target is not a RUNNING SPOT job"
                )
        else:
            victim = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'RUNNING' AND priority = 'SPOT'
                ORDER BY submitted_epoch DESC, job_id DESC
                LIMIT 1
                """
            ).fetchone()
            if victim is None:
                raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No RUNNING SPOT job to evict")

        reserved = int(victim["reserved_cents"])

        # Evict victim -> PREEMPTED (terminal).
        conn.execute(
            """
            UPDATE jobs
            SET status = 'PREEMPTED', worker_node_id = NULL, lease_until_epoch = NULL,
                version = version + 1
            WHERE job_id = ?
            """,
            (victim["job_id"],),
        )
        if reserved > 0:
            record_ledger(
                conn, victim["tenant_id"], victim["job_id"], "PREEMPT_RELEASE", reserved, -reserved, now_ep
            )
        if victim["voucher_code"]:
            conn.execute(
                "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?",
                (victim["voucher_code"],),
            )
        comp_base = reserved if reserved > 0 else int(victim["pre_voucher_cents"])
        compensation = max(1, round_half_up(Fraction(comp_base * 15, 100)))
        record_ledger(
            conn, victim["tenant_id"], victim["job_id"], "PREEMPT_COMPENSATION", compensation, 0, now_ep
        )

        # Hand off the HIGH job to the worker.
        lease_until = now_ep + lease_sec
        conn.execute(
            """
            UPDATE jobs
            SET status = 'RUNNING', worker_node_id = ?, lease_until_epoch = ?, version = version + 1
            WHERE job_id = ?
            """,
            (node_id, lease_until, high["job_id"]),
        )
        claimed = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (high["job_id"],)).fetchone()

        return {
            "evicted_job_id": victim["job_id"],
            "evicted_tenant_id": victim["tenant_id"],
            "refunded_cents": reserved,
            "compensation_cents": compensation,
            "claimed_job": _job_dict(claimed),
        }
