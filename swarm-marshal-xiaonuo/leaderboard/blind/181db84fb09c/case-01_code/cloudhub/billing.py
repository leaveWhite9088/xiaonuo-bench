# -*- coding: utf-8 -*-
"""CloudHub billing, voucher, org-binding & platform audit module (`cloudhub/billing.py`).

依据《全局架构契约》v2 §2/§13/§14.1/§15 实现：
- 精确有理数三段累进阶梯 + 等级折扣 + 优先级 + 高峰/SPOT 豁免计价（最终一次 half-up）；
  并新增 `EXACT_WINDOW` 逐秒整数联算（§13）。
- 代金券建单、充值、对账单、平台审计、企业组织绑定（bind_parent）。
仅使用标准库（fractions）+ sqlite3，禁止 float 与 round()。
"""
from __future__ import annotations

import time
from fractions import Fraction

from .db import TIER_DEFAULTS, db_session, record_ledger

# 机型单价（美分 / GPU秒）——契约 1.2
GPU_BASE_CENTS = {
    "A10": 2,
    "L40": 5,
    "H100": 12,
}

# 优先级系数——契约 1.3
PRIORITY_MULT = {
    "NORMAL": Fraction(1),
    "HIGH": Fraction(5, 4),   # 1.25
    "SPOT": Fraction(7, 10),  # 0.70
}

# 三段累进时长阶梯（按秒，作用于单价）——契约 1.4
SEGMENT_1_SEC = 600
SEGMENT_2_SEC = 3600  # 1..600 全额，601..3600 八折，>3600 六折
SEG_RATE_1 = Fraction(1)
SEG_RATE_2 = Fraction(4, 5)   # 80%
SEG_RATE_3 = Fraction(3, 5)   # 60%

# 高峰时段（UTC 小时 9 <= h < 21）——契约 1.5
PEAK_START_HOUR = 9
PEAK_END_HOUR = 21
PEAK_MULT = Fraction(6, 5)  # 1.20

# 可享受高峰上浮的优先级（SPOT 绝对豁免）
PEAK_ELIGIBLE = frozenset({"NORMAL", "HIGH"})

# ===== EXACT_WINDOW 整数联算常量（契约 §13）=====
PEAK_MODE_SUBMIT_TIME = "SUBMIT_TIME"
PEAK_MODE_EXACT_WINDOW = "EXACT_WINDOW"
PEAK_MODES = frozenset({PEAK_MODE_SUBMIT_TIME, PEAK_MODE_EXACT_WINDOW})

# 百分比（整数），分母 100_000_000 = 100(w)×100(p)×100(tier)×100(prio)
TIER_PCT = {"STARTER": 100, "GROWTH": 90, "ENTERPRISE": 80}
PRIO_PCT = {"NORMAL": 100, "HIGH": 125, "SPOT": 70}
EXACT_DEN = 100_000_000


class ServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _require_int(value, field: str) -> int:
    """严格整型校验：拒绝 bool / float / str / None 等非 int 值。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceError(400, "INVALID_ARGUMENT", f"{field} must be an integer")
    return value


def _half_up(value: Fraction) -> int:
    """对正有理数做一次标准半美分四舍五入（half-up）：floor(x + 1/2)。

    对正数等价于 (num*2 + den)//(den*2)，全程整数运算无 float。
    """
    num = value.numerator
    den = value.denominator
    return (num * 2 + den) // (den * 2)


def _estimate_exact_window(
    gpu_type: str,
    secs: int,
    tier: str,
    priority: str,
    epoch: int,
) -> int:
    """§13 EXACT_WINDOW：对 [epoch, epoch+secs) 逐秒整数联算，一次 half-up。"""
    unit = GPU_BASE_CENTS[gpu_type]
    is_spot = priority == "SPOT"
    total = 0  # Σ_k w(k) * p(t)
    for k in range(secs):
        if k < 600:
            w = 100
        elif k < 3600:
            w = 80
        else:
            w = 60
        if is_spot:
            p = 100  # SPOT 全时段绝对免高峰
        else:
            h = ((epoch + k) // 3600) % 24
            p = 120 if PEAK_START_HOUR <= h < PEAK_END_HOUR else 100
        total += w * p
    num = unit * total * TIER_PCT[tier] * PRIO_PCT[priority]
    return (2 * num + EXACT_DEN) // (2 * EXACT_DEN)


def estimate_cost_cents(
    gpu_type: str,
    seconds: int,
    tier: str,
    priority: str,
    submitted_epoch: int,
    peak_mode: str = PEAK_MODE_SUBMIT_TIME,
) -> int:
    """精确计算应付美分（纯函数、无副作用）。

    - peak_mode=="SUBMIT_TIME"（默认）：沿用 v1 行为——按 submitted_epoch 所属整小时
      判定整单高峰；三段累进小计 S 再乘 tier/priority/peak，最终一次 half-up。
    - peak_mode=="EXACT_WINDOW"：按 §13 逐秒整数联算高峰分摊。
    """
    if gpu_type not in GPU_BASE_CENTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported gpu_type: {gpu_type}")
    if priority not in PRIORITY_MULT:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported priority: {priority}")
    if tier not in TIER_DEFAULTS:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported tier: {tier}")
    if not isinstance(peak_mode, str) or peak_mode not in PEAK_MODES:
        raise ServiceError(400, "INVALID_ARGUMENT", f"Unsupported peak_mode: {peak_mode!r}")

    secs = _require_int(seconds, "seconds")
    epoch = _require_int(submitted_epoch, "submitted_epoch")
    if secs < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "seconds must be non-negative")

    if peak_mode == PEAK_MODE_EXACT_WINDOW:
        return _estimate_exact_window(gpu_type, secs, tier, priority, epoch)

    # ---- SUBMIT_TIME：完全沿用 v1 §2 行为 ----
    unit = Fraction(GPU_BASE_CENTS[gpu_type])

    # 三段累进（按秒）
    s1 = min(secs, SEGMENT_1_SEC)
    s2 = min(max(secs - SEGMENT_1_SEC, 0), SEGMENT_2_SEC - SEGMENT_1_SEC)
    s3 = max(secs - SEGMENT_2_SEC, 0)
    subtotal = unit * (
        Fraction(s1) * SEG_RATE_1
        + Fraction(s2) * SEG_RATE_2
        + Fraction(s3) * SEG_RATE_3
    )

    tier_discount = Fraction(str(TIER_DEFAULTS[tier]["discount"]))
    prio_mult = PRIORITY_MULT[priority]

    utc_hour = (epoch // 3600) % 24
    if priority in PEAK_ELIGIBLE and PEAK_START_HOUR <= utc_hour < PEAK_END_HOUR:
        peak_mult = PEAK_MULT
    else:
        peak_mult = Fraction(1)

    amount = subtotal * tier_discount * prio_mult * peak_mult
    return _half_up(amount)


def create_tenant(db_path: str, payload: dict) -> dict:
    tid = str(payload.get("tenant_id") or "").strip()
    name = str(payload.get("name") or "").strip()
    tier = str(payload.get("tier") or "").strip()
    secret = str(payload.get("api_secret") or "").strip()
    now_raw = payload.get("now_epoch")
    now_ep = _require_int(now_raw, "now_epoch") if now_raw is not None else int(time.time())
    if not tid or not name or not secret or tier not in TIER_DEFAULTS:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid tenant fields")

    quota = TIER_DEFAULTS[tier]["quota_gpu_sec"]
    with db_session(db_path) as conn:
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


def create_voucher(db_path: str, payload: dict) -> dict:
    code = str(payload.get("code") or "").strip()
    tid = str(payload.get("tenant_id") or "").strip()
    disc = _require_int(payload.get("discount_cents"), "discount_cents")
    min_sp = _require_int(payload.get("min_spend_cents", 0), "min_spend_cents")
    exp = _require_int(payload.get("expires_at_epoch"), "expires_at_epoch")
    if not code or not tid or disc <= 0 or min_sp < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid voucher arguments")

    with db_session(db_path) as conn:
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


def topup_tenant(db_path: str, tenant_id: str, payload: dict) -> dict:
    amt = _require_int(payload.get("amount_cents"), "amount_cents")
    if amt <= 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "amount_cents must be > 0")
    now_raw = payload.get("now_epoch")
    now_ep = _require_int(now_raw, "now_epoch") if now_raw is not None else int(time.time())

    with db_session(db_path) as conn:
        t_row = conn.execute("SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if not t_row:
            raise ServiceError(404, "NOT_FOUND", "Tenant not found")
        bal, frz = record_ledger(conn, tenant_id, None, "TOPUP", amt, 0, now_ep)
    return {
        "tenant_id": tenant_id,
        "balance_cents": bal,
        "frozen_cents": frz,
    }


def bind_parent(db_path: str, tenant_id: str, payload: dict) -> dict:
    """§14.1 企业组织共享授信池：把子租户绑定到 ENTERPRISE 母租户下。"""
    parent_pid = payload.get("parent_tenant_id")
    if not isinstance(parent_pid, str) or not parent_pid.strip():
        raise ServiceError(400, "INVALID_ARGUMENT", "parent_tenant_id must be a non-empty string")
    parent_pid = parent_pid.strip()

    credit_limit = _require_int(payload.get("credit_limit_cents"), "credit_limit_cents")
    if credit_limit < 0:
        raise ServiceError(400, "INVALID_ARGUMENT", "credit_limit_cents must be >= 0")
    if tenant_id == parent_pid:
        raise ServiceError(400, "INVALID_ARGUMENT", "tenant cannot bind to itself")

    with db_session(db_path) as conn:
        mother = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (parent_pid,)).fetchone()
        child = conn.execute("SELECT * FROM tenants WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if not mother or not child:
            raise ServiceError(404, "NOT_FOUND", "parent or tenant not found")

        # 母须 ENTERPRISE，子须 STARTER/GROWTH
        if mother["tier"] != "ENTERPRISE" or child["tier"] not in ("STARTER", "GROWTH"):
            raise ServiceError(409, "INVALID_ORG_BINDING", "invalid tier for org binding")
        # 禁两级以上嵌套：母自身 parent 必须 NULL
        if mother["parent_tenant_id"] is not None:
            raise ServiceError(409, "INVALID_ORG_BINDING", "parent tenant cannot itself have a parent")
        # 子不能已是别人之母
        is_mother = conn.execute(
            "SELECT 1 FROM tenants WHERE parent_tenant_id = ? LIMIT 1", (tenant_id,)
        ).fetchone()
        if is_mother:
            raise ServiceError(409, "INVALID_ORG_BINDING", "tenant is already a parent of others")
        # 活跃作业期间禁换不同母账户
        cur_parent = child["parent_tenant_id"]
        if cur_parent is not None and cur_parent != parent_pid:
            active = conn.execute(
                "SELECT 1 FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
                (tenant_id,),
            ).fetchone()
            if active:
                raise ServiceError(409, "INVALID_ORG_BINDING", "cannot rebind tenant with active jobs")
        # 新授信额度不得低于已划拨
        if credit_limit < int(child["org_drawn_cents"]):
            raise ServiceError(409, "INVALID_ORG_BINDING", "credit_limit below org_drawn_cents")

        conn.execute(
            "UPDATE tenants SET parent_tenant_id = ?, credit_limit_cents = ? WHERE tenant_id = ?",
            (parent_pid, credit_limit, tenant_id),
        )
        upd = conn.execute(
            "SELECT tenant_id, parent_tenant_id, credit_limit_cents, org_drawn_cents FROM tenants WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()

    return {
        "tenant_id": upd["tenant_id"],
        "parent_tenant_id": upd["parent_tenant_id"],
        "credit_limit_cents": int(upd["credit_limit_cents"]),
        "org_drawn_cents": int(upd["org_drawn_cents"]),
    }


def get_statement(db_path: str, tenant_id: str) -> dict:
    with db_session(db_path) as conn:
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
        # 契约 10：实扣含 SETTLE + CANCEL_PENALTY
        charged_sum = sum(
            -(r["delta_available"] + r["delta_frozen"])
            for r in ledger
            if r["entry_type"] in ("SETTLE", "CANCEL_PENALTY")
        )

        # §15.1 补贴总额（本租户 PREEMPT_COMPENSATION 入账之和）
        subsidy_row = conn.execute(
            """
            SELECT COALESCE(SUM(delta_available), 0) AS s
            FROM ledger_entries WHERE tenant_id = ? AND entry_type = 'PREEMPT_COMPENSATION'
            """,
            (tenant_id,),
        ).fetchone()
        total_subsidy = int(subsidy_row["s"])

        # §15.1 组织 used + 活跃 reserved GPU 秒
        parent_id = t["parent_tenant_id"]
        root = parent_id if parent_id else tenant_id
        members = [root]
        for c in conn.execute(
            "SELECT tenant_id FROM tenants WHERE parent_tenant_id = ?", (root,)
        ).fetchall():
            members.append(c["tenant_id"])
        seen: set = set()
        uniq_members = []
        for m in members:
            if m not in seen:
                seen.add(m)
                uniq_members.append(m)

        org_used_plus_reserved = 0
        for m in uniq_members:
            trow = conn.execute("SELECT used_gpu_sec FROM tenants WHERE tenant_id = ?", (m,)).fetchone()
            used = int(trow["used_gpu_sec"]) if trow else 0
            jrow = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_gpu_sec), 0) AS s
                FROM jobs WHERE tenant_id = ? AND status IN ('QUEUED', 'RUNNING')
                """,
                (m,),
            ).fetchone()
            org_used_plus_reserved += used + int(jrow["s"])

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
            "ledger_count": len(ledger),
            "ledger": ledger,
            # §15.1 新增字段
            "parent_tenant_id": parent_id,
            "credit_limit_cents": int(t["credit_limit_cents"]),
            "org_drawn_cents": int(t["org_drawn_cents"]),
            "total_subsidy_cents": total_subsidy,
            "org_used_plus_reserved_gpu_sec": int(org_used_plus_reserved),
        }


def get_platform_audit(db_path: str) -> dict:
    with db_session(db_path) as conn:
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
        tot_rev = sum(
            -(int(r["delta_available"]) + int(r["delta_frozen"])) for r in rev_rows
        )

        # §15.2 补贴支出与净收入
        subsidy_row = conn.execute(
            "SELECT COALESCE(SUM(delta_available), 0) AS s FROM ledger_entries WHERE entry_type = 'PREEMPT_COMPENSATION'"
        ).fetchone()
        total_subsidy = int(subsidy_row["s"])
        net_rev = tot_rev - total_subsidy

        # §15.2 组织划拨借贷守恒
        org_row = conn.execute(
            "SELECT COALESCE(SUM(delta_available), 0) AS s FROM ledger_entries WHERE entry_type IN ('ORG_TRANSFER_OUT', 'ORG_TRANSFER_IN')"
        ).fetchone()
        org_net = int(org_row["s"])
        org_transfer_balanced = org_net == 0

        anomalies: list = []
        # 契约 10：总冻结必须等于活跃作业 reserved 之和
        if tot_frz != active_escrow:
            anomalies.append(f"frozen_mismatch:{tot_frz}!={active_escrow}")

        for t in tenants:
            tid = t["tenant_id"]
            bal = int(t["balance_cents"])
            frz = int(t["frozen_cents"])
            if bal < 0 or frz < 0:
                anomalies.append(f"negative_balance:{tid}")
            sums = conn.execute(
                """
                SELECT COALESCE(SUM(delta_available), 0) AS da, COALESCE(SUM(delta_frozen), 0) AS df
                FROM ledger_entries WHERE tenant_id = ?
                """,
                (tid,),
            ).fetchone()
            # 全局不变式：账本累计必须与余额/冻结一致（含 MIGRATION_BASELINE 基线）
            if int(sums["da"]) != bal or int(sums["df"]) != frz:
                anomalies.append(f"ledger_drift:{tid}")

        if not org_transfer_balanced:
            anomalies.append({"type": "org_transfer_imbalance", "sum_delta_available": org_net})

        return {
            "all_balanced": len(anomalies) == 0,
            "total_available_cents": tot_avail,
            "total_frozen_cents": tot_frz,
            "active_escrow_cents": active_escrow,
            "total_platform_revenue_cents": tot_rev,
            "anomalies": anomalies,
            # §15.2 新增字段
            "total_subsidy_cents": total_subsidy,
            "net_platform_revenue_cents": net_rev,
            "org_transfer_balanced": org_transfer_balanced,
        }
