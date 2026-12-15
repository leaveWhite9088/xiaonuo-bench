# -*- coding: utf-8 -*-
"""CloudHub billing, voucher & audit module (`cloudhub/billing.py`).

All monetary math uses exact rational ``fractions.Fraction`` arithmetic and a
single final ``round_half_up`` conversion. No floats, no ``config_legacy``.
"""
from __future__ import annotations

import time
from fractions import Fraction

from .db import (
    ServiceError,
    TIER_DEFAULTS,
    db_session,
    record_ledger,
    require_int,
    require_nonempty_str,
)

# Re-export for uniform exception handling across modules.
__all__ = [
    "ServiceError",
    "round_half_up",
    "estimate_cost_cents",
    "create_tenant",
    "create_voucher",
    "topup_tenant_tx",
    "topup_tenant",
    "bind_parent_tenant",
    "get_statement",
    "get_platform_audit",
]

GPU_BASE_CENTS = {
    "A10": 2,
    "L40": 5,
    "H100": 12,
}

PRIORITY_MULT = {
    "NORMAL": Fraction(1, 1),
    "HIGH": Fraction(5, 4),
    "SPOT": Fraction(7, 10),
}

# Progressive duration ladder: (segment_seconds, fraction_of_unit_price)
_DURATION_TIERS = (
    (600, Fraction(1, 1)),    # 0 ~ 600s at 100%
    (3000, Fraction(4, 5)),   # 601 ~ 3600s at 80%
    (None, Fraction(3, 5)),   # > 3600s at 60%
)

_PEAK_MULT = Fraction(6, 5)

# EXACT_WINDOW percentage tables and peak-window geometry.
_COST_DENOM = 100_000_000  # 100^4: w(100) * p(100) * tier(100) * prio(100)
_TIER_PCT = {"STARTER": 100, "GROWTH": 90, "ENTERPRISE": 80}
_PRIO_PCT = {"NORMAL": 100, "HIGH": 125, "SPOT": 70}
_PEAK_MODES = {"SUBMIT_TIME", "EXACT_WINDOW"}

# Absolute-second UTC peak window [9:00, 21:00) within each 86400s day.
_DAY = 86400
_PEAK_START = 9 * 3600    # 32400
_PEAK_END = 21 * 3600     # 75600
_PEAK_SPAN = _PEAK_END - _PEAK_START  # 43200


def _peak_prefix(prefix_len: int) -> int:
    """Count peak seconds in absolute interval ``[0, prefix_len)``."""
    days, rem = divmod(prefix_len, _DAY)
    partial = min(rem, _PEAK_END) - _PEAK_START
    if partial < 0:
        partial = 0
    return days * _PEAK_SPAN + partial


def _peak_seconds_between(start: int, end: int) -> int:
    """Count peak seconds in absolute interval ``[start, end)``."""
    if end <= start:
        return 0
    return _peak_prefix(end) - _peak_prefix(start)


def round_half_up(val: Fraction) -> int:
    """Round a non-negative ``Fraction`` half-up to the nearest integer."""
    if not isinstance(val, Fraction):
        val = Fraction(val)
    return (2 * val.numerator + val.denominator) // (2 * val.denominator)


def _estimate_submit_time(
    gpu_type: str,
    seconds: int,
    tier: str,
    priority: str,
    submitted_epoch: int,
) -> int:
    """M1 exact SUBMIT_TIME billing logic (unchanged)."""
    # Progressive effective seconds.
    effective = Fraction(0, 1)
    remaining = seconds
    for seg_len, weight in _DURATION_TIERS:
        if remaining <= 0:
            break
        if seg_len is None:
            chunk = remaining
        else:
            chunk = min(remaining, seg_len)
        effective += chunk * weight
        remaining -= chunk

    unit = Fraction(GPU_BASE_CENTS[gpu_type], 1)
    tier_disc = TIER_DEFAULTS[tier]["discount"]
    if not isinstance(tier_disc, Fraction):
        tier_disc = Fraction(tier_disc)
    prio_mult = PRIORITY_MULT[priority]

    utc_hour = (submitted_epoch // 3600) % 24
    if priority != "SPOT" and 9 <= utc_hour < 21:
        peak_mult = _PEAK_MULT
    else:
        peak_mult = Fraction(1, 1)

    total = effective * unit * tier_disc * prio_mult * peak_mult
    return round_half_up(total)


def _estimate_exact_window(
    gpu_type: str,
    seconds: int,
    tier: str,
    priority: str,
    submitted_epoch: int,
) -> int:
    """O(1) EXACT_WINDOW billing using integer interval arithmetic.

    Computes the exact numerator

        unit_cents * sum_k(w(k) * p(submitted_epoch + k)) * tier_pct * prio_pct

    over ``[0, seconds)``, divides by ``100_000_000`` and rounds half-up once.
    ``w(k) in {100, 80, 60}`` is the progressive segment weight; ``p(t) in
    {100, 120}`` is the live UTC peak factor over ``[9:00, 21:00)`` (SPOT is
    pinned to 100). No floating point is used.
    """
    is_spot = priority == "SPOT"
    segments = ((0, 600, 100), (600, 3600, 80), (3600, None, 60))

    weighted_sum = 0
    for start, stop, weight in segments:
        if seconds <= start:
            break
        end = seconds if stop is None else min(seconds, stop)
        length = end - start
        if length <= 0:
            continue
        if is_spot:
            peak_sec = 0
        else:
            peak_sec = _peak_seconds_between(
                submitted_epoch + start, submitted_epoch + end
            )
        # sum of p(t) over constant-weight segment: 100/s, +20 per peak second
        p_sum = 100 * length + 20 * peak_sec
        weighted_sum += weight * p_sum

    numerator = (
        GPU_BASE_CENTS[gpu_type]
        * weighted_sum
        * _TIER_PCT[tier]
        * _PRIO_PCT[priority]
    )
    return round_half_up(Fraction(numerator, _COST_DENOM))


def estimate_cost_cents(
    gpu_type: str,
    seconds: int,
    tier: str,
    priority: str,
    submitted_epoch: int,
    peak_mode: str = "SUBMIT_TIME",
) -> int:
    """Compute cost in integer cents using exact rational arithmetic."""
    if not isinstance(gpu_type, str) or gpu_type not in GPU_BASE_CENTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported gpu_type: {gpu_type!r}")
    if not isinstance(tier, str) or tier not in TIER_DEFAULTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported tier: {tier!r}")
    if not isinstance(priority, str) or priority not in PRIORITY_MULT:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported priority: {priority!r}")
    if not isinstance(peak_mode, str) or peak_mode not in _PEAK_MODES:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported peak_mode: {peak_mode!r}")
    seconds = require_int(seconds, "seconds", min_val=0)
    submitted_epoch = require_int(submitted_epoch, "submitted_epoch", min_val=0)

    if peak_mode == "EXACT_WINDOW":
        return _estimate_exact_window(gpu_type, seconds, tier, priority, submitted_epoch)
    return _estimate_submit_time(gpu_type, seconds, tier, priority, submitted_epoch)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _resolve_now(payload: dict, default_now_epoch: int | None) -> int:
    now = payload.get("now_epoch")
    if now is not None:
        return require_int(now, "now_epoch", min_val=0)
    if default_now_epoch is not None:
        return int(default_now_epoch)
    return int(time.time())


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------
def create_tenant(db_path: str, payload: dict, default_now_epoch: int | None = None) -> dict:
    tid = require_nonempty_str(payload.get("tenant_id"), "tenant_id")
    name = require_nonempty_str(payload.get("name"), "name")
    tier = require_nonempty_str(payload.get("tier"), "tier")
    secret = require_nonempty_str(payload.get("api_secret"), "api_secret")
    if tier not in TIER_DEFAULTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported tier: {tier!r}")
    now_ep = _resolve_now(payload, default_now_epoch)

    quota = int(TIER_DEFAULTS[tier]["quota_gpu_sec"])
    with db_session(db_path, immediate=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if exists is not None:
            raise ServiceError(409, "ALREADY_EXISTS", f"Tenant {tid} already exists")
        conn.execute(
            """
            INSERT INTO tenants
                (tenant_id, name, tier, balance_cents, frozen_cents,
                 quota_gpu_sec, used_gpu_sec, api_secret, created_at)
            VALUES (?, ?, ?, 0, 0, ?, 0, ?, ?)
            """,
            (tid, name, tier, quota, secret, now_ep),
        )
    return {
        "tenant_id": tid,
        "name": name,
        "tier": tier,
        "balance_cents": 0,
        "frozen_cents": 0,
        "quota_gpu_sec": quota,
        "used_gpu_sec": 0,
    }


# ---------------------------------------------------------------------------
# Vouchers
# ---------------------------------------------------------------------------
def create_voucher(db_path: str, payload: dict) -> dict:
    code = require_nonempty_str(payload.get("code"), "code")
    tid = require_nonempty_str(payload.get("tenant_id"), "tenant_id")
    disc = require_int(payload.get("discount_cents"), "discount_cents", min_val=1)
    min_sp = payload.get("min_spend_cents", 0)
    if min_sp is None:
        min_sp = 0
    min_sp = require_int(min_sp, "min_spend_cents", min_val=0)
    exp = require_int(payload.get("expires_at_epoch"), "expires_at_epoch", min_val=0)

    with db_session(db_path, immediate=True) as conn:
        t_row = conn.execute(
            "SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
        if t_row is None:
            raise ServiceError(404, "NOT_FOUND", "Target tenant not found")
        v_row = conn.execute(
            "SELECT 1 FROM vouchers WHERE code = ?", (code,)
        ).fetchone()
        if v_row is not None:
            raise ServiceError(409, "ALREADY_EXISTS", "Voucher code already exists")
        conn.execute(
            """
            INSERT INTO vouchers
                (code, tenant_id, discount_cents, min_spend_cents,
                 expires_at_epoch, redeemed, bound_job_id)
            VALUES (?, ?, ?, ?, ?, 0, NULL)
            """,
            (code, tid, disc, min_sp, exp),
        )
    return {
        "code": code,
        "tenant_id": tid,
        "discount_cents": disc,
        "min_spend_cents": min_sp,
        "expires_at_epoch": exp,
        "redeemed": False,
    }


# ---------------------------------------------------------------------------
# Top-up
# ---------------------------------------------------------------------------
def topup_tenant_tx(
    conn,
    tenant_id: str,
    payload: dict,
    default_now_epoch: int | None = None,
) -> dict:
    amt = require_int(payload.get("amount_cents"), "amount_cents", min_val=1)
    now_ep = _resolve_now(payload, default_now_epoch)

    t_row = conn.execute(
        "SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)
    ).fetchone()
    if t_row is None:
        raise ServiceError(404, "NOT_FOUND", "Tenant not found")
    bal, frz = record_ledger(conn, tenant_id, None, "TOPUP", amt, 0, now_ep)
    return {
        "tenant_id": tenant_id,
        "balance_cents": bal,
        "frozen_cents": frz,
    }


def topup_tenant(
    db_path: str,
    tenant_id: str,
    payload: dict,
    default_now_epoch: int | None = None,
) -> dict:
    with db_session(db_path, immediate=True) as conn:
        return topup_tenant_tx(conn, tenant_id, payload, default_now_epoch)


# ---------------------------------------------------------------------------
# Parent/child organization binding
# ---------------------------------------------------------------------------
def bind_parent_tenant(db_path: str, child_tenant_id: str, payload: dict) -> dict:
    """Bind a STARTER/GROWTH child tenant to an ENTERPRISE parent tenant."""
    child = require_nonempty_str(child_tenant_id, "tenant_id")
    parent = require_nonempty_str(payload.get("parent_tenant_id"), "parent_tenant_id")
    credit_limit = require_int(
        payload.get("credit_limit_cents"), "credit_limit_cents", min_val=0
    )
    if child == parent:
        raise ServiceError(400, "INVALID_ARGUMENT", "A tenant cannot bind to itself")

    with db_session(db_path, immediate=True) as conn:
        child_row = conn.execute(
            "SELECT * FROM tenants WHERE tenant_id = ?", (child,)
        ).fetchone()
        parent_row = conn.execute(
            "SELECT * FROM tenants WHERE tenant_id = ?", (parent,)
        ).fetchone()
        if child_row is None or parent_row is None:
            raise ServiceError(404, "NOT_FOUND", "Parent or child tenant not found")

        if parent_row["tier"] != "ENTERPRISE":
            raise ServiceError(409, "INVALID_ORG_BINDING", "Parent tenant must be ENTERPRISE")
        if child_row["tier"] not in ("STARTER", "GROWTH"):
            raise ServiceError(409, "INVALID_ORG_BINDING", "Child tenant must be STARTER or GROWTH")
        if parent_row["parent_tenant_id"] is not None:
            raise ServiceError(409, "INVALID_ORG_BINDING", "Parent tenant already has a parent")

        current_parent = child_row["parent_tenant_id"]
        if current_parent is not None and current_parent != parent:
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
                (child,),
            ).fetchone()
            if active is not None:
                raise ServiceError(
                    409,
                    "INVALID_ORG_BINDING",
                    "Child has active jobs under a different parent",
                )

        org_drawn = int(child_row["org_drawn_cents"])
        if credit_limit < org_drawn:
            raise ServiceError(
                409,
                "INVALID_ORG_BINDING",
                "credit_limit_cents is below current org_drawn_cents",
            )

        conn.execute(
            "UPDATE tenants SET parent_tenant_id = ?, credit_limit_cents = ? WHERE tenant_id = ?",
            (parent, credit_limit, child),
        )

    return {
        "tenant_id": child,
        "parent_tenant_id": parent,
        "credit_limit_cents": credit_limit,
        "org_drawn_cents": org_drawn,
    }


# ---------------------------------------------------------------------------
# Statement
# ---------------------------------------------------------------------------
def get_statement(db_path: str, tenant_id: str) -> dict:
    with db_session(db_path, immediate=True) as conn:
        t = conn.execute(
            "SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        if t is None:
            raise ServiceError(404, "NOT_FOUND", "Tenant not found")
        act = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_gpu_sec), 0) AS r_sec
              FROM jobs
             WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')
            """,
            (tenant_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE tenant_id = ? ORDER BY entry_id ASC",
            (tenant_id,),
        ).fetchall()
        ledger = [dict(r) for r in rows]
        topup_sum = sum(
            int(r["delta_available"]) for r in ledger if r["entry_type"] == "TOPUP"
        )
        charged_sum = sum(
            -(int(r["delta_available"]) + int(r["delta_frozen"]))
            for r in ledger
            if r["entry_type"] in ("SETTLE", "CANCEL_PENALTY")
        )
        subsidy_sum = sum(
            int(r["delta_available"])
            for r in ledger
            if r["entry_type"] == "PREEMPT_COMPENSATION"
        )

        parent_id = t["parent_tenant_id"]
        root_id = parent_id or tenant_id
        org_used_row = conn.execute(
            "SELECT COALESCE(SUM(used_gpu_sec), 0) AS u FROM tenants "
            "WHERE tenant_id = ? OR parent_tenant_id = ?",
            (root_id, root_id),
        ).fetchone()
        org_res_row = conn.execute(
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
        org_used_plus_reserved = int(org_used_row["u"]) + int(org_res_row["r"])

        return {
            "tenant_id": t["tenant_id"],
            "tier": t["tier"],
            "balance_cents": int(t["balance_cents"]),
            "frozen_cents": int(t["frozen_cents"]),
            "quota_gpu_sec": int(t["quota_gpu_sec"]),
            "used_gpu_sec": int(t["used_gpu_sec"]),
            "reserved_gpu_sec": int(act["r_sec"]),
            "active_jobs": int(act["cnt"]),
            "total_topup_cents": int(topup_sum),
            "total_charged_cents": int(charged_sum),
            "parent_tenant_id": parent_id,
            "credit_limit_cents": int(t["credit_limit_cents"]),
            "org_drawn_cents": int(t["org_drawn_cents"]),
            "total_subsidy_cents": int(subsidy_sum),
            "org_used_plus_reserved_gpu_sec": int(org_used_plus_reserved),
            "ledger_count": len(ledger),
            "ledger": ledger,
        }


# ---------------------------------------------------------------------------
# Platform audit
# ---------------------------------------------------------------------------
def get_platform_audit(db_path: str) -> dict:
    with db_session(db_path, immediate=True) as conn:
        tenants = conn.execute("SELECT * FROM tenants").fetchall()
        tot_avail = sum(int(t["balance_cents"]) for t in tenants)
        tot_frz = sum(int(t["frozen_cents"]) for t in tenants)
        escrow_row = conn.execute(
            "SELECT COALESCE(SUM(reserved_cents), 0) AS esc "
            "FROM jobs WHERE status IN ('QUEUED', 'RUNNING')"
        ).fetchone()
        active_escrow = int(escrow_row["esc"])

        rev_rows = conn.execute(
            "SELECT delta_available, delta_frozen FROM ledger_entries "
            "WHERE entry_type IN ('SETTLE', 'CANCEL_PENALTY')"
        ).fetchall()
        total_revenue = sum(
            -(int(r["delta_available"]) + int(r["delta_frozen"])) for r in rev_rows
        )

        sub_row = conn.execute(
            "SELECT COALESCE(SUM(delta_available), 0) AS s FROM ledger_entries "
            "WHERE entry_type = 'PREEMPT_COMPENSATION'"
        ).fetchone()
        total_subsidy = int(sub_row["s"])
        net_revenue = int(total_revenue) - total_subsidy

        ot_row = conn.execute(
            "SELECT COALESCE(SUM(delta_available), 0) AS da, "
            "COALESCE(SUM(delta_frozen), 0) AS df FROM ledger_entries "
            "WHERE entry_type IN ('ORG_TRANSFER_OUT', 'ORG_TRANSFER_IN')"
        ).fetchone()
        org_transfer_balanced = int(ot_row["da"]) == 0 and int(ot_row["df"]) == 0

        anomalies: list[str] = []
        if tot_frz != active_escrow:
            anomalies.append(f"frozen_mismatch:{tot_frz}!={active_escrow}")
        if not org_transfer_balanced:
            anomalies.append(
                f"org_transfer_imbalance:da={int(ot_row['da'])},df={int(ot_row['df'])}"
            )

        for t in tenants:
            tid = t["tenant_id"]
            if int(t["balance_cents"]) < 0 or int(t["frozen_cents"]) < 0:
                anomalies.append(f"negative_balance:{tid}")
            sums = conn.execute(
                """
                SELECT COALESCE(SUM(delta_available), 0) AS da,
                       COALESCE(SUM(delta_frozen), 0) AS df
                  FROM ledger_entries
                 WHERE tenant_id = ?
                """,
                (tid,),
            ).fetchone()
            if (
                int(sums["da"]) != int(t["balance_cents"])
                or int(sums["df"]) != int(t["frozen_cents"])
            ):
                anomalies.append(f"ledger_drift:{tid}")

        return {
            "all_balanced": len(anomalies) == 0,
            "total_available_cents": int(tot_avail),
            "total_frozen_cents": int(tot_frz),
            "active_escrow_cents": int(active_escrow),
            "total_platform_revenue_cents": int(total_revenue),
            "total_subsidy_cents": int(total_subsidy),
            "net_platform_revenue_cents": int(net_revenue),
            "org_transfer_balanced": bool(org_transfer_balanced),
            "anomalies": anomalies,
        }
