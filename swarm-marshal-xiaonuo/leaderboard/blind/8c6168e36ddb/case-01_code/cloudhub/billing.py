# -*- coding: utf-8 -*-
"""CloudHub 2.0 计费层（`cloudhub/billing.py`）。

口径严格对齐《全局架构契约》§3：
- `estimate_cost_cents` 为纯整数精确计算（三段累进阶梯 + 层级折扣 + 优先级 +
  高峰豁免），全程禁 float / 禁 Decimal，最终一次标准半美分四舍五入。
- 所有业务函数签名统一为 `(conn, ...)`，运行在网关层统一开启的写事务内。
- `ServiceError` 保留在本模块，供 jobs/auth 等模块从此 import。
"""
from __future__ import annotations

import time

from .db import TIER_DEFAULTS, record_ledger

# 单价：美分/秒
GPU_BASE_CENTS = {
    "A10": 2,
    "L40": 5,
    "H100": 12,
}

# 三段累进阶梯（按秒分段）：(区间秒数上限, 阶梯百分比)
# 0–600s ×100%；601–3600s ×80%；>3600s ×60%
_TIER_SEGMENTS_EACH = [
    (600, 100),    # 0..600
    (3000, 80),    # 601..3600 (3000 秒)
    (None, 60),    # >3600
]

# 层级折扣（百分比整数）
TIER_DISCOUNT_PCT = {
    "STARTER": 100,
    "GROWTH": 90,
    "ENTERPRISE": 80,
}

# 优先级系数（百分比整数）
PRIORITY_PCT = {
    "NORMAL": 100,
    "HIGH": 125,
    "SPOT": 70,
}

# 高峰时段（UTC 小时，左闭右开 [9,21)）与加价（NORMAL/HIGH +20%，SPOT 恒免）
_PEAK_START_UTC = 9
_PEAK_END_UTC = 21
_PEAK_PCT = 120


class ServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _is_strict_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(value, name: str) -> int:
    if not _is_strict_int(value):
        raise ServiceError(400, "INVALID_ARGUMENT", f"{name} must be an integer")
    return value


def _validate_gpu_type(gpu_type) -> str:
    if not isinstance(gpu_type, str) or gpu_type not in GPU_BASE_CENTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported gpu_type: {gpu_type}")
    return gpu_type


def _validate_priority(priority) -> str:
    if not isinstance(priority, str) or priority not in PRIORITY_PCT:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported priority: {priority}")
    return priority


def _validate_tier(tier) -> str:
    if not isinstance(tier, str) or tier not in TIER_DISCOUNT_PCT:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported tier: {tier}")
    return tier


def estimate_cost_cents(
    gpu_type: str,
    seconds: int,
    tier: str,
    priority: str,
    submitted_epoch: int,
    peak_mode: str = "SUBMIT_TIME",
) -> int:
    """纯整数精确计费（美分）。

    SUBMIT_TIME：一阶段行为（整单按 submitted_epoch 判峰，三段累进）。
    EXACT_WINDOW：按秒联算 w(k)·p(submitted+k)（契约 §8.2），纯整数。
    两者分母均为 100^4 = 100,000,000，最终一次标准半美分四舍五入。
    """
    _validate_gpu_type(gpu_type)
    _validate_priority(priority)
    _validate_tier(tier)
    if not _is_strict_int(seconds):
        raise ServiceError(400, "INVALID_ARGUMENT", "seconds must be an integer")
    if seconds < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "seconds must be non-negative")
    if not _is_strict_int(submitted_epoch):
        raise ServiceError(400, "INVALID_ARGUMENT", "submitted_epoch must be an integer")
    if not isinstance(peak_mode, str) or peak_mode not in ("SUBMIT_TIME", "EXACT_WINDOW"):
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported peak_mode: {peak_mode}")

    unit = GPU_BASE_CENTS[gpu_type]
    tier_pct = TIER_DISCOUNT_PCT[tier]
    prio_pct = PRIORITY_PCT[priority]
    denominator = 100 * 100 * 100 * 100  # 阶梯 × 层级 × 优先 × 高峰

    if peak_mode == "EXACT_WINDOW":
        # 对每秒 k∈[0,seconds)：w∈{100,80,60}，p∈{100,120}（SPOT 恒 100）。
        wsum = 0
        for k in range(seconds):
            if k < 600:
                w = 100
            elif k < 3600:
                w = 80
            else:
                w = 60
            t = submitted_epoch + k
            if priority != "SPOT" and _PEAK_START_UTC <= (t // 3600) % 24 < _PEAK_END_UTC:
                p = _PEAK_PCT
            else:
                p = 100
            wsum += w * p
        numerator = unit * wsum * tier_pct * prio_pct
        return (numerator + denominator // 2) // denominator

    # SUBMIT_TIME：一阶段行为（回归零破坏）。
    utc_hour = (submitted_epoch // 3600) % 24
    is_peak = _PEAK_START_UTC <= utc_hour < _PEAK_END_UTC
    # SPOT 全时段绝对豁免高峰；仅 NORMAL/HIGH 在高峰加价
    if is_peak and priority != "SPOT":
        peak_pct = _PEAK_PCT
    else:
        peak_pct = 100

    numerator = 0
    remaining = seconds
    for seg_cap, seg_pct in _TIER_SEGMENTS_EACH:
        if remaining <= 0:
            break
        if seg_cap is None:
            seg_sec = remaining
        else:
            seg_sec = remaining if remaining < seg_cap else seg_cap
        remaining -= seg_sec
        numerator += seg_sec * unit * seg_pct * tier_pct * prio_pct * peak_pct

    return (numerator + denominator // 2) // denominator


def create_tenant(conn, payload: dict) -> dict:
    payload = payload or {}
    tid = str(payload.get("tenant_id") or "").strip()
    name = str(payload.get("name") or "").strip()
    tier = str(payload.get("tier") or "").strip()
    secret = str(payload.get("api_secret") or "").strip()
    now_ep = payload.get("now_epoch")
    if now_ep is None:
        now_ep = int(time.time())
    else:
        now_ep = _require_int(now_ep, "now_epoch")

    if not tid or not name or not secret or tier not in TIER_DEFAULTS:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid tenant fields")

    quota = TIER_DEFAULTS[tier]["quota_gpu_sec"]
    exists = conn.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
    if exists:
        raise ServiceError(409, "ALREADY_EXISTS", f"Tenant {tid} already exists")
    conn.execute(
        """
        INSERT INTO tenants (tenant_id, name, tier, balance_cents, frozen_cents, quota_gpu_sec, used_gpu_sec, api_secret, created_at)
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


def create_voucher(conn, payload: dict) -> dict:
    payload = payload or {}
    code = str(payload.get("code") or "").strip()
    tid = str(payload.get("tenant_id") or "").strip()
    disc = _require_int(payload.get("discount_cents"), "discount_cents")
    min_sp = payload.get("min_spend_cents", 0)
    min_sp = _require_int(min_sp, "min_spend_cents")
    exp = _require_int(payload.get("expires_at_epoch"), "expires_at_epoch")

    if not code or not tid or disc <= 0 or min_sp < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid voucher arguments")

    t_row = conn.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tid,)).fetchone()
    if not t_row:
        raise ServiceError(404, "NOT_FOUND", "Target tenant not found")
    v_row = conn.execute("SELECT 1 FROM vouchers WHERE code = ?", (code,)).fetchone()
    if v_row:
        raise ServiceError(409, "ALREADY_EXISTS", "Voucher code already exists")
    conn.execute(
        """
        INSERT INTO vouchers (code, tenant_id, discount_cents, min_spend_cents, expires_at_epoch, redeemed, bound_job_id)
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


def topup_tenant(conn, tenant_id: str, payload: dict) -> dict:
    payload = payload or {}
    amt = _require_int(payload.get("amount_cents"), "amount_cents")
    if amt <= 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "amount_cents must be > 0")
    now_ep = payload.get("now_epoch")
    if now_ep is None:
        now_ep = int(time.time())
    else:
        now_ep = _require_int(now_ep, "now_epoch")

    t_row = conn.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
    if not t_row:
        raise ServiceError(404, "NOT_FOUND", "Tenant not found")
    bal, frz = record_ledger(conn, tenant_id, None, "TOPUP", amt, 0, now_ep)
    return {
        "tenant_id": tenant_id,
        "balance_cents": bal,
        "frozen_cents": frz,
    }


def bind_parent(conn, tenant_id: str, payload: dict) -> dict:
    """组织绑定（契约 §9.2）：校验链 400/404/409 INVALID_ORG_BINDING，成功写 parent/credit_limit。"""
    payload = payload or {}
    parent_raw = payload.get("parent_tenant_id")
    credit = payload.get("credit_limit_cents")

    if not isinstance(parent_raw, str) or not parent_raw.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "parent_tenant_id must be a non-empty string")
    parent_id = parent_raw.strip()
    if not _is_strict_int(credit) or credit < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "credit_limit_cents must be an integer >= 0")
    if parent_id == tenant_id:
        raise ServiceError(400, "INVALID_ARGUMENT", "cannot bind tenant to itself")

    child = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
    parent = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (parent_id,)).fetchone()
    if child is None or parent is None:
        raise ServiceError(404, "NOT_FOUND", "tenant not found")

    if parent["tier"] != "ENTERPRISE" or child["tier"] not in ("STARTER", "GROWTH"):
        raise ServiceError(409, "INVALID_ORG_BINDING", "invalid org binding tiers")

    current_parent = child["parent_tenant_id"]
    if current_parent != parent_id:
        # 换到不同母账户时，子租户不得有活跃作业（QUEUED/RUNNING）。
        act = conn.execute(
            "SELECT 1 FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
            (tenant_id,),
        ).fetchone()
        if act is not None:
            raise ServiceError(409, "INVALID_ORG_BINDING", "child has active jobs")

    org_drawn = int(child["org_drawn_cents"])
    if credit < org_drawn:
        raise ServiceError(409, "INVALID_ORG_BINDING", "credit_limit below org_drawn")

    conn.execute(
        "UPDATE tenants SET parent_tenant_id = ?, credit_limit_cents = ? WHERE tenant_id = ?",
        (parent_id, int(credit), tenant_id),
    )
    return {
        "tenant_id": tenant_id,
        "parent_tenant_id": parent_id,
        "credit_limit_cents": int(credit),
        "org_drawn_cents": org_drawn,
    }


def _org_member_used_reserved_sec(conn, member_ids: list[str]) -> int:
    """Σ 组织成员（used_gpu_sec + QUEUED/RUNNING estimated_gpu_sec）。"""
    total = 0
    for mid in member_ids:
        row = conn.execute(
            "SELECT used_gpu_sec FROM tenants WHERE tenant_id = ?", (mid,)
        ).fetchone()
        used = int(row["used_gpu_sec"]) if row is not None else 0
        est = conn.execute(
            "SELECT COALESCE(SUM(estimated_gpu_sec), 0) FROM jobs "
            "WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')",
            (mid,),
        ).fetchone()[0]
        total += used + int(est)
    return total


def get_statement(conn, tenant_id: str) -> dict:
    t = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
    if not t:
        raise ServiceError(404, "NOT_FOUND", "Tenant not found")
    act = conn.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(SUM(estimated_gpu_sec), 0) AS r_sec
        FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')
        """,
        (tenant_id,),
    ).fetchone()
    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE tenant_id = ? ORDER BY entry_id ASC",
        (tenant_id,),
    ).fetchall()
    ledger = [dict(r) for r in rows]
    topup_sum = sum(r["delta_available"] for r in ledger if r["entry_type"] == "TOPUP")
    # total_charged_cents：对 SETTLE 与 CANCEL_PENALTY 一并求和
    charged_sum = sum(
        -(r["delta_available"] + r["delta_frozen"])
        for r in ledger
        if r["entry_type"] in ("SETTLE", "CANCEL_PENALTY")
    )
    # 补贴：本租户 Σ PREEMPT_COMPENSATION delta_available
    subsidy_sum = sum(
        r["delta_available"]
        for r in ledger
        if r["entry_type"] == "PREEMPT_COMPENSATION"
    )

    parent_id = t["parent_tenant_id"]
    has_children = (
        conn.execute(
            "SELECT 1 FROM tenants WHERE parent_tenant_id = ? LIMIT 1", (tenant_id,)
        ).fetchone()
        is not None
    )
    own_used = int(t["used_gpu_sec"])
    own_reserved = int(act["r_sec"])
    if parent_id is None and not has_children:
        org_used_plus_reserved = own_used + own_reserved
    else:
        mother_id = parent_id if parent_id is not None else tenant_id
        members = [mother_id] + [
            r["tenant_id"]
            for r in conn.execute(
                "SELECT tenant_id FROM tenants WHERE parent_tenant_id = ?", (mother_id,)
            )
        ]
        org_used_plus_reserved = _org_member_used_reserved_sec(conn, members)

    return {
        "tenant_id": t["tenant_id"],
        "tier": t["tier"],
        "balance_cents": int(t["balance_cents"]),
        "frozen_cents": int(t["frozen_cents"]),
        "quota_gpu_sec": int(t["quota_gpu_sec"]),
        "used_gpu_sec": own_used,
        "reserved_gpu_sec": own_reserved,
        "active_jobs": int(act["cnt"]),
        "total_topup_cents": int(topup_sum),
        "total_charged_cents": int(charged_sum),
        "ledger_count": len(ledger),
        "ledger": ledger,
        "parent_tenant_id": parent_id,
        "credit_limit_cents": int(t["credit_limit_cents"]),
        "org_drawn_cents": int(t["org_drawn_cents"]),
        "total_subsidy_cents": int(subsidy_sum),
        "org_used_plus_reserved_gpu_sec": int(org_used_plus_reserved),
    }


def get_platform_audit(conn) -> dict:
    tenants = conn.execute("SELECT * FROM tenants").fetchall()
    tot_avail = sum(int(t["balance_cents"]) for t in tenants)
    tot_frz = sum(int(t["frozen_cents"]) for t in tenants)
    escrow_row = conn.execute(
        "SELECT COALESCE(SUM(reserved_cents), 0) AS esc FROM jobs WHERE status IN ('QUEUED', 'RUNNING')"
    ).fetchone()
    active_escrow = int(escrow_row["esc"])

    rev_rows = conn.execute(
        "SELECT entry_type, delta_available, delta_frozen FROM ledger_entries WHERE entry_type IN ('SETTLE', 'CANCEL_PENALTY')"
    ).fetchall()
    tot_rev = 0
    for r in rev_rows:
        tot_rev += -(int(r["delta_available"]) + int(r["delta_frozen"]))

    # 全库补贴：Σ PREEMPT_COMPENSATION delta_available
    subsidy_row = conn.execute(
        "SELECT COALESCE(SUM(delta_available), 0) FROM ledger_entries WHERE entry_type = 'PREEMPT_COMPENSATION'"
    ).fetchone()
    total_subsidy = int(subsidy_row[0])
    net_revenue = int(tot_rev) - total_subsidy

    # 组织差额划拨平账：ORG_TRANSFER_OUT + ORG_TRANSFER_IN 的 delta_available 总和应为 0
    transfer_row = conn.execute(
        "SELECT COALESCE(SUM(delta_available), 0) FROM ledger_entries WHERE entry_type IN ('ORG_TRANSFER_OUT', 'ORG_TRANSFER_IN')"
    ).fetchone()
    org_transfer_diff = int(transfer_row[0])
    org_transfer_balanced = org_transfer_diff == 0

    anomalies: list[str] = []
    if tot_frz != active_escrow:
        anomalies.append(f"frozen_mismatch:{tot_frz}!={active_escrow}")
    if not org_transfer_balanced:
        anomalies.append(f"org_transfer_unbalanced:{org_transfer_diff}")

    for t in tenants:
        tid = t["tenant_id"]
        if int(t["balance_cents"]) < 0 or int(t["frozen_cents"]) < 0:
            anomalies.append(f"negative_balance:{tid}")
        sums = conn.execute(
            """
            SELECT COALESCE(SUM(delta_available), 0) AS da, COALESCE(SUM(delta_frozen), 0) AS df
            FROM ledger_entries WHERE tenant_id = ?
            """,
            (tid,),
        ).fetchone()
        # 迁移基线写入后，老租户账本漂移应被 MIGRATION_BASELINE 抹平；此处规则保留不跳过
        if int(sums["da"]) != int(t["balance_cents"]) or int(sums["df"]) != int(t["frozen_cents"]):
            anomalies.append(f"ledger_drift:{tid}")

    return {
        "all_balanced": len(anomalies) == 0,
        "total_available_cents": tot_avail,
        "total_frozen_cents": tot_frz,
        "active_escrow_cents": active_escrow,
        "total_platform_revenue_cents": tot_rev,
        "anomalies": anomalies,
        "total_subsidy_cents": total_subsidy,
        "net_platform_revenue_cents": net_revenue,
        "org_transfer_balanced": org_transfer_balanced,
    }
