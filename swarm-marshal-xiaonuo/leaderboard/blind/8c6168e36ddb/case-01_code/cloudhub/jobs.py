# -*- coding: utf-8 -*-
"""CloudHub 2.0 job state machine (`cloudhub/jobs.py`).

All business functions take an already-opened ``conn`` and run inside the
gateway-owned ``BEGIN IMMEDIATE`` write transaction (see GLOBAL_CONTRACT §2.2 /
§4). This removes the legacy "check on a separate read connection" races and
guarantees single-writer serialization under SQLite.

Second-stage additions (contract §7–§9):
  * ``peak_mode`` full chain (SUBMIT_TIME / EXACT_WINDOW).
  * settle voucher reversal (§8.3).
  * organisation-level quota ceiling (§9.3).
  * atomic org credit top-up transfer (§9.4).
  * ``preempt_job`` high-priority preemption (§7).
"""
from __future__ import annotations

import time
import uuid

from .billing import ServiceError, estimate_cost_cents
from .db import TIER_DEFAULTS, record_ledger

_GPU_TYPES = ("A10", "L40", "H100")
_PRIORITIES = ("HIGH", "NORMAL", "SPOT")
_PEAK_MODES = ("SUBMIT_TIME", "EXACT_WINDOW")


def _is_int(x) -> bool:
    """Strict JSON integer check: reject bool, float, numeric strings."""
    return isinstance(x, int) and not isinstance(x, bool)


def _row_get(row, key, default=None):
    """Tolerant row getter (handles legacy rows lacking a freshly-added column)."""
    try:
        keys = row.keys()
    except AttributeError:  # pragma: no cover - defensive
        return default
    return row[key] if key in keys else default


def _now(payload: dict) -> int:
    """Resolve server clock (§1): payload now_epoch if present else wall clock."""
    n = payload.get("now_epoch")
    if n is None:
        return int(time.time())
    if not _is_int(n):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be an integer")
    return n


def _job_dict(row) -> dict:
    keys = row.keys()
    return {
        "job_id": row["job_id"],
        "tenant_id": row["tenant_id"],
        "status": row["status"],
        "gpu_type": row["gpu_type"],
        "priority": row["priority"],
        "estimated_gpu_sec": int(row["estimated_gpu_sec"]),
        "actual_gpu_sec": int(row["actual_gpu_sec"]) if row["actual_gpu_sec"] is not None else None,
        "billable_gpu_sec": int(row["billable_gpu_sec"]) if "billable_gpu_sec" in keys and row["billable_gpu_sec"] is not None else None,
        "pre_voucher_cents": int(row["pre_voucher_cents"]) if "pre_voucher_cents" in keys and row["pre_voucher_cents"] is not None else None,
        "discount_cents": int(row["discount_cents"]) if "discount_cents" in keys and row["discount_cents"] is not None else None,
        "reserved_cents": int(row["reserved_cents"]),
        "final_charge_cents": int(row["final_charge_cents"]) if row["final_charge_cents"] is not None else None,
        "penalty_cents": int(row["penalty_cents"] or 0),
        "voucher_code": row["voucher_code"],
        "peak_mode": row["peak_mode"] if "peak_mode" in keys and row["peak_mode"] is not None else "SUBMIT_TIME",
        "submitted_epoch": int(row["submitted_epoch"]),
        "ttl_until_epoch": int(row["ttl_until_epoch"]) if "ttl_until_epoch" in keys and row["ttl_until_epoch"] is not None else None,
        "retry_count": int(row["retry_count"]),
        "max_retries": int(row["max_retries"]),
        "worker_node_id": row["worker_node_id"],
        "lease_until_epoch": int(row["lease_until_epoch"]) if row["lease_until_epoch"] is not None else None,
        "version": int(row["version"]),
    }


# ---------------------------------------------------------------------------
# organisation helpers (§9)
# ---------------------------------------------------------------------------
def _org_mother_and_members(conn, tenant_id, t_row):
    """Return ``(mother_row, [member_ids])`` when the tenant belongs to an org.

    A tenant is an org member when it is a child (``parent_tenant_id`` set) or
    it is itself a mother (has at least one child). Returns ``None`` for a plain
    unbound tenant so stage-one behaviour is preserved exactly.
    """
    parent_id = _row_get(t_row, "parent_tenant_id")
    if parent_id:
        mother_id = parent_id
    else:
        has_child = conn.execute(
            "SELECT 1 FROM tenants WHERE parent_tenant_id = ? LIMIT 1", (tenant_id,)
        ).fetchone()
        if not has_child:
            return None
        mother_id = tenant_id

    mother = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (mother_id,)).fetchone()
    if not mother:
        return None
    children = conn.execute(
        "SELECT tenant_id FROM tenants WHERE parent_tenant_id = ?", (mother_id,)
    ).fetchall()
    member_ids = [mother_id]
    for c in children:
        if c["tenant_id"] not in member_ids:
            member_ids.append(c["tenant_id"])
    return mother, member_ids


def _check_org_quota(conn, tenant_id, t_row, add_sec: int) -> None:
    """Enforce the organisation-level quota ceiling (§9.3)."""
    org = _org_mother_and_members(conn, tenant_id, t_row)
    if not org:
        return
    mother, member_ids = org
    total = 0
    for mid in member_ids:
        mrow = conn.execute(
            "SELECT used_gpu_sec FROM tenants WHERE tenant_id = ?", (mid,)
        ).fetchone()
        if not mrow:
            continue
        active = conn.execute(
            "SELECT COALESCE(SUM(estimated_gpu_sec), 0) AS s FROM jobs "
            "WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')",
            (mid,),
        ).fetchone()
        total += int(mrow["used_gpu_sec"]) + int(active["s"])
    if total + int(add_sec) > int(mother["quota_gpu_sec"]):
        raise ServiceError(409, "QUOTA_EXCEEDED", "Organisation GPU quota exceeded")


def _apply_org_transfer(conn, child_id: str, shortfall: int, now_ep: int, job_id: str,
                        fail_code: str, fail_msg: str) -> None:
    """Atomic differential credit top-up from mother to child (§9.4).

    Validates ``org_drawn + shortfall <= credit_limit`` and mother balance, then
    writes ORG_TRANSFER_OUT (mother) / ORG_TRANSFER_IN (child) and bumps the
    child's ``org_drawn_cents``. Any failure raises the supplied 402 error and
    the caller's whole transaction rolls back.
    """
    child = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (child_id,)).fetchone()
    if not child:
        raise ServiceError(402, fail_code, fail_msg)
    parent_id = _row_get(child, "parent_tenant_id")
    if not parent_id:
        # Not an org child: no credit facility available.
        raise ServiceError(402, fail_code, fail_msg)
    credit_limit = int(_row_get(child, "credit_limit_cents", 0) or 0)
    org_drawn = int(_row_get(child, "org_drawn_cents", 0) or 0)
    if org_drawn + shortfall > credit_limit:
        raise ServiceError(402, fail_code, fail_msg)
    mother = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (parent_id,)).fetchone()
    if not mother or int(mother["balance_cents"]) < shortfall:
        raise ServiceError(402, fail_code, fail_msg)

    record_ledger(conn, parent_id, job_id, "ORG_TRANSFER_OUT", -shortfall, 0, now_ep)
    record_ledger(conn, child_id, job_id, "ORG_TRANSFER_IN", shortfall, 0, now_ep)
    conn.execute(
        "UPDATE tenants SET org_drawn_cents = org_drawn_cents + ? WHERE tenant_id = ?",
        (shortfall, child_id),
    )


# ---------------------------------------------------------------------------
# submit
# ---------------------------------------------------------------------------
def submit_job(conn, tenant_id: str, payload: dict) -> dict:
    gpu_type = payload.get("gpu_type")
    priority = payload.get("priority")
    est = payload.get("estimated_gpu_sec")
    sub_ep = payload.get("submitted_epoch")
    ttl_raw = payload.get("ttl_seconds", 600)
    max_ret_raw = payload.get("max_retries", 1)
    job_id_raw = payload.get("job_id")
    v_code = payload.get("voucher_code")
    peak_mode_raw = payload.get("peak_mode", "SUBMIT_TIME")

    # ---- strict type / range validation (§1) ----
    if not isinstance(gpu_type, str) or gpu_type.strip() not in _GPU_TYPES:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid gpu_type")
    if not isinstance(priority, str) or priority.strip() not in _PRIORITIES:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid priority")
    gpu_type = gpu_type.strip()
    priority = priority.strip()

    if not isinstance(peak_mode_raw, str) or peak_mode_raw.strip() not in _PEAK_MODES:
        raise ServiceError(400, "INVALID_ARGUMENT", "peak_mode must be SUBMIT_TIME or EXACT_WINDOW")
    peak_mode = peak_mode_raw.strip()

    if not _is_int(est) or not (1 <= est <= 86400):
        raise ServiceError(400, "INVALID_ARGUMENT", "estimated_gpu_sec must be integer 1..86400")
    if not _is_int(sub_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "submitted_epoch must be an integer")
    if not _is_int(ttl_raw) or ttl_raw < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "ttl_seconds must be integer >= 1")
    if not _is_int(max_ret_raw) or not (0 <= max_ret_raw <= 5):
        raise ServiceError(400, "INVALID_ARGUMENT", "max_retries must be integer 0..5")
    ttl_sec = ttl_raw
    max_ret = max_ret_raw

    if job_id_raw is None:
        job_id = uuid.uuid4().hex[:12]
    else:
        if not isinstance(job_id_raw, str) or not job_id_raw.strip():
            raise ServiceError(400, "INVALID_ARGUMENT", "job_id must be a non-empty string")
        job_id = job_id_raw.strip()

    if v_code is not None:
        if not isinstance(v_code, str) or not v_code.strip():
            raise ServiceError(400, "INVALID_ARGUMENT", "voucher_code must be a non-empty string")
        v_code = v_code.strip()

    # ---- all checks + insert share the same transaction ----
    dup = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if dup:
        raise ServiceError(409, "ALREADY_EXISTS", "job_id already exists")

    t_row = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
    if not t_row:
        raise ServiceError(404, "NOT_FOUND", "Tenant not found")

    tier = t_row["tier"]
    max_conc = int(TIER_DEFAULTS[tier]["max_concurrent"])
    act = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_gpu_sec), 0) AS r_sec "
        "FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')",
        (tenant_id,),
    ).fetchone()
    if int(act["cnt"]) >= max_conc:
        raise ServiceError(409, "CONCURRENCY_LIMIT_EXCEEDED", "Too many active jobs")
    if int(t_row["used_gpu_sec"]) + int(act["r_sec"]) + int(est) > int(t_row["quota_gpu_sec"]):
        raise ServiceError(409, "QUOTA_EXCEEDED", "Monthly GPU quota exceeded")

    # §9.3 organisation-level quota ceiling (mother + all children).
    _check_org_quota(conn, tenant_id, t_row, int(est))

    pre_cents = int(estimate_cost_cents(
        gpu_type, int(est), tier, priority, int(sub_ep), peak_mode=peak_mode
    ))

    # ---- voucher validation chain ----
    disc_cents = 0
    if v_code is not None:
        v = conn.execute("SELECT * FROM vouchers WHERE code = ?", (v_code,)).fetchone()
        if not v:
            raise ServiceError(404, "NOT_FOUND", "Voucher not found")
        if v["tenant_id"] != tenant_id:
            raise ServiceError(403, "TENANT_FORBIDDEN", "Voucher belongs to another tenant")
        if int(v["redeemed"]) != 0 or v["bound_job_id"] is not None:
            raise ServiceError(409, "VOUCHER_ALREADY_USED", "Voucher already used")
        if int(sub_ep) > int(v["expires_at_epoch"]):
            raise ServiceError(400, "VOUCHER_EXPIRED", "Voucher expired")
        if pre_cents < int(v["min_spend_cents"]):
            raise ServiceError(400, "VOUCHER_MIN_SPEND_NOT_MET", "Minimum spend not met")
        disc_cents = min(int(v["discount_cents"]), pre_cents)
        conn.execute("UPDATE vouchers SET bound_job_id = ? WHERE code = ?", (job_id, v_code))

    reserved = pre_cents - disc_cents
    if int(t_row["balance_cents"]) < reserved:
        if _row_get(t_row, "parent_tenant_id"):
            # Child tenant: atomic org credit top-up for the shortfall (§9.4).
            shortfall = reserved - int(t_row["balance_cents"])
            _apply_org_transfer(
                conn, tenant_id, shortfall, int(sub_ep), job_id,
                "INSUFFICIENT_BALANCE", "Insufficient available balance and credit",
            )
        else:
            raise ServiceError(402, "INSUFFICIENT_BALANCE", "Insufficient available balance")

    record_ledger(conn, tenant_id, job_id, "RESERVE", -reserved, reserved, int(sub_ep))

    ttl_until = int(sub_ep) + ttl_sec
    conn.execute(
        """
        INSERT INTO jobs (
            job_id, tenant_id, status, gpu_type, priority, estimated_gpu_sec,
            pre_voucher_cents, discount_cents, reserved_cents, voucher_code,
            peak_mode, submitted_epoch, ttl_until_epoch, max_retries, retry_count, version
        ) VALUES (?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
        """,
        (
            job_id,
            tenant_id,
            gpu_type,
            priority,
            int(est),
            pre_cents,
            disc_cents,
            reserved,
            v_code,
            peak_mode,
            int(sub_ep),
            ttl_until,
            max_ret,
        ),
    )

    return {
        "job_id": job_id,
        "tenant_id": tenant_id,
        "status": "QUEUED",
        "gpu_type": gpu_type,
        "priority": priority,
        "estimated_gpu_sec": int(est),
        "reserved_cents": reserved,
        "pre_voucher_cents": pre_cents,
        "discount_cents": disc_cents,
        "peak_mode": peak_mode,
        "submitted_epoch": int(sub_ep),
        "ttl_until_epoch": ttl_until,
        "max_retries": max_ret,
        "retry_count": 0,
    }


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------
def get_job(conn, tenant_id: str, job_id: str) -> dict:
    row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if row["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden job access")
    return _job_dict(row)


# ---------------------------------------------------------------------------
# claim (atomic pick)
# ---------------------------------------------------------------------------
def claim_job(conn, payload: dict) -> dict:
    node_id = payload.get("worker_node_id")
    now_ep = payload.get("now_epoch")
    lease_raw = payload.get("lease_seconds", 60)

    if not isinstance(node_id, str) or not node_id.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "worker_node_id is required")
    node_id = node_id.strip()
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be an integer")
    if not _is_int(lease_raw) or lease_raw < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "lease_seconds must be integer >= 1")
    lease_sec = lease_raw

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
        (int(now_ep),),
    ).fetchone()
    if not row:
        return {"job": None}

    lease_until = int(now_ep) + lease_sec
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
def settle_job(conn, tenant_id: str, job_id: str, payload: dict) -> dict:
    actual = payload.get("actual_gpu_sec")
    now_ep = _now(payload)

    if not _is_int(actual) or actual < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "actual_gpu_sec must be integer >= 1")

    job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not job:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if job["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
    if job["status"] != "RUNNING":
        raise ServiceError(409, "INVALID_STATE_TRANSITION", f"Cannot settle from {job['status']}")

    t_row = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
    est_sec = int(job["estimated_gpu_sec"])
    peak_mode = _row_get(job, "peak_mode", "SUBMIT_TIME") or "SUBMIT_TIME"

    billable_sec = min(int(actual), est_sec * 12 // 10)
    actual_pre = int(estimate_cost_cents(
        job["gpu_type"], billable_sec, t_row["tier"], job["priority"],
        int(job["submitted_epoch"]), peak_mode=peak_mode
    ))

    # §8.3 voucher reversal (all modes): if actual_pre drops below the bound
    # voucher's min_spend the discount is revoked; otherwise honour it.
    disc = min(int(job["discount_cents"]), actual_pre)
    if job["voucher_code"]:
        v = conn.execute(
            "SELECT min_spend_cents FROM vouchers WHERE code = ?", (job["voucher_code"],)
        ).fetchone()
        if v is not None and actual_pre < int(v["min_spend_cents"]):
            disc = 0
    if disc < 0:
        disc = 0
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
            if _row_get(t_row, "parent_tenant_id"):
                shortfall = extra - int(t_row["balance_cents"])
                _apply_org_transfer(
                    conn, tenant_id, shortfall, now_ep, job_id,
                    "INSUFFICIENT_BALANCE_FOR_OVERRUN", "Insufficient balance for overrun",
                )
            else:
                raise ServiceError(402, "INSUFFICIENT_BALANCE_FOR_OVERRUN", "Insufficient balance for overrun")
        record_ledger(conn, tenant_id, job_id, "SETTLE", -extra, -reserved, now_ep)

    if job["voucher_code"]:
        conn.execute("UPDATE vouchers SET redeemed = 1 WHERE code = ?", (job["voucher_code"],))

    conn.execute(
        "UPDATE tenants SET used_gpu_sec = used_gpu_sec + ? WHERE tenant_id = ?",
        (int(actual), tenant_id),
    )
    conn.execute(
        """
        UPDATE jobs
        SET status = 'SUCCEEDED', actual_gpu_sec = ?, billable_gpu_sec = ?, final_charge_cents = ?,
            version = version + 1
        WHERE job_id = ?
        """,
        (int(actual), billable_sec, final_charge, job_id),
    )
    after = conn.execute(
        "SELECT balance_cents, frozen_cents FROM tenants WHERE tenant_id = ?", (tenant_id,)
    ).fetchone()
    return {
        "job_id": job_id,
        "status": "SUCCEEDED",
        "actual_gpu_sec": int(actual),
        "billable_gpu_sec": billable_sec,
        "reserved_cents": reserved,
        "final_charge_cents": final_charge,
        "refunded_cents": refunded,
        "extra_charged_cents": extra,
        "balance_cents": int(after["balance_cents"]),
        "frozen_cents": int(after["frozen_cents"]),
    }


# ---------------------------------------------------------------------------
# fail
# ---------------------------------------------------------------------------
def fail_job(conn, tenant_id: str, job_id: str, payload: dict) -> dict:
    reason = payload.get("reason") or "worker_error"
    now_ep = _now(payload)

    job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not job:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if job["tenant_id"] != tenant_id:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Forbidden")
    if job["status"] != "RUNNING":
        raise ServiceError(409, "INVALID_STATE_TRANSITION", "Only RUNNING jobs can fail")

    reserved = int(job["reserved_cents"])
    bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", reserved, -reserved, now_ep)
    if job["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?", (job["voucher_code"],)
        )
    conn.execute(
        "UPDATE jobs SET status = 'FAILED', failure_reason = ?, version = version + 1 WHERE job_id = ?",
        (str(reason), job_id),
    )
    return {
        "job_id": job_id,
        "status": "FAILED",
        "refunded_cents": reserved,
        "balance_cents": bal,
        "frozen_cents": frz,
    }


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------
def cancel_job(conn, tenant_id: str, job_id: str, payload: dict) -> dict:
    now_ep = _now(payload)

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
        bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep)
    else:
        # RUNNING cancellation: hold 10% penalty (integer floor) and clear it
        # from frozen via CANCEL_PENALTY so no escrow is stranded.
        penalty = reserved * 10 // 100
        refund = reserved - penalty
        bal, frz = record_ledger(conn, tenant_id, job_id, "CANCEL_RELEASE", refund, -refund, now_ep)
        record_ledger(conn, tenant_id, job_id, "CANCEL_PENALTY", 0, -penalty, now_ep)

    if job["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?", (job["voucher_code"],)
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


# ---------------------------------------------------------------------------
# reap
# ---------------------------------------------------------------------------
def reap_jobs(conn, payload: dict) -> dict:
    now_ep = payload.get("now_epoch")
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be an integer")

    exp_cnt = 0
    req_cnt = 0
    fail_cnt = 0

    # QUEUED whose TTL has elapsed -> expire (full release + voucher rollback).
    q_rows = conn.execute(
        "SELECT * FROM jobs WHERE status = 'QUEUED' AND ttl_until_epoch < ?",
        (now_ep,),
    ).fetchall()
    for r in q_rows:
        res = int(r["reserved_cents"])
        record_ledger(conn, r["tenant_id"], r["job_id"], "CANCEL_RELEASE", res, -res, now_ep)
        if r["voucher_code"]:
            conn.execute(
                "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?", (r["voucher_code"],)
            )
        conn.execute(
            "UPDATE jobs SET status = 'EXPIRED', version = version + 1 WHERE job_id = ?", (r["job_id"],)
        )
        exp_cnt += 1

    # RUNNING whose lease elapsed -> requeue (keep escrow untouched) or fail.
    r_rows = conn.execute(
        "SELECT * FROM jobs WHERE status = 'RUNNING' AND lease_until_epoch < ?",
        (now_ep,),
    ).fetchall()
    for r in r_rows:
        if int(r["retry_count"]) < int(r["max_retries"]):
            # Preserve frozen escrow: do NOT write any ledger on requeue.
            new_ttl = max(int(r["ttl_until_epoch"]), now_ep + 300)
            conn.execute(
                """
                UPDATE jobs
                SET status = 'QUEUED', retry_count = retry_count + 1,
                    worker_node_id = NULL, lease_until_epoch = NULL, ttl_until_epoch = ?, version = version + 1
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
                    "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?", (r["voucher_code"],)
                )
            conn.execute(
                "UPDATE jobs SET status = 'FAILED', version = version + 1 WHERE job_id = ?", (r["job_id"],)
            )
            fail_cnt += 1

    return {"expired_count": exp_cnt, "requeued_count": req_cnt, "failed_count": fail_cnt}


# ---------------------------------------------------------------------------
# preempt (§7)
# ---------------------------------------------------------------------------
def preempt_job(conn, payload: dict) -> dict:
    """High-priority preemption: evict a running SPOT job to dispatch a HIGH one.

    Contract §7. Runs inside the caller's single write transaction.
    """
    node_id = payload.get("worker_node_id")
    now_ep = payload.get("now_epoch")
    lease_raw = payload.get("lease_seconds", 60)
    evict_id = payload.get("evict_job_id")

    if not isinstance(node_id, str) or not node_id.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "worker_node_id is required")
    node_id = node_id.strip()
    if not _is_int(now_ep):
        raise ServiceError(400, "INVALID_ARGUMENT", "now_epoch must be an integer")
    if not _is_int(lease_raw) or lease_raw < 1:
        raise ServiceError(400, "INVALID_ARGUMENT", "lease_seconds must be integer >= 1")
    lease_sec = lease_raw
    if evict_id is not None:
        if not isinstance(evict_id, str) or not evict_id.strip():
            raise ServiceError(400, "INVALID_ARGUMENT", "evict_job_id must be a non-empty string")
        evict_id = evict_id.strip()

    # ---- target: earliest queued HIGH job whose TTL is still live ----
    target = conn.execute(
        """
        SELECT * FROM jobs
        WHERE status = 'QUEUED' AND priority = 'HIGH' AND ttl_until_epoch >= ?
        ORDER BY submitted_epoch ASC, job_id ASC
        LIMIT 1
        """,
        (int(now_ep),),
    ).fetchone()
    if not target:
        raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No queued HIGH job to run")

    # ---- victim: explicit evict_job_id or the latest submitted running SPOT ----
    if evict_id is not None:
        victim = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (evict_id,)).fetchone()
        if not victim:
            raise ServiceError(404, "NOT_FOUND", "Evict job not found")
        if victim["status"] != "RUNNING" or victim["priority"] != "SPOT":
            raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "Evict job is not a running SPOT job")
    else:
        victim = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'RUNNING' AND priority = 'SPOT'
            ORDER BY submitted_epoch DESC, job_id DESC
            LIMIT 1
            """
        ).fetchone()
        if not victim:
            raise ServiceError(409, "PREEMPTION_NOT_APPLICABLE", "No running SPOT job to evict")

    victim_id = victim["job_id"]
    victim_tenant = victim["tenant_id"]
    reserved = int(victim["reserved_cents"])

    # ---- evict victim: terminal PREEMPTED, refund escrow, unbind voucher ----
    conn.execute(
        """
        UPDATE jobs
        SET status = 'PREEMPTED', worker_node_id = NULL, lease_until_epoch = NULL, version = version + 1
        WHERE job_id = ?
        """,
        (victim_id,),
    )
    if reserved > 0:
        record_ledger(conn, victim_tenant, victim_id, "PREEMPT_RELEASE", reserved, -reserved, int(now_ep))
    if victim["voucher_code"]:
        conn.execute(
            "UPDATE vouchers SET bound_job_id = NULL, redeemed = 0 WHERE code = ?", (victim["voucher_code"],)
        )

    # ---- compensation: platform-funded, 15% of basis, min 1 cent, half-up ----
    base = reserved if reserved > 0 else int(_row_get(victim, "pre_voucher_cents", 0) or 0)
    comp = max(1, (base * 15 + 50) // 100)
    record_ledger(conn, victim_tenant, victim_id, "PREEMPT_COMPENSATION", comp, 0, int(now_ep))

    # ---- hand off target HIGH -> RUNNING with a fresh lease ----
    lease_until = int(now_ep) + lease_sec
    conn.execute(
        """
        UPDATE jobs
        SET status = 'RUNNING', worker_node_id = ?, lease_until_epoch = ?, version = version + 1
        WHERE job_id = ?
        """,
        (node_id, lease_until, target["job_id"]),
    )
    claimed = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (target["job_id"],)).fetchone()

    return {
        "evicted_job_id": victim_id,
        "evicted_tenant_id": victim_tenant,
        "refunded_cents": reserved,
        "compensation_cents": comp,
        "claimed_job": _job_dict(claimed),
    }
