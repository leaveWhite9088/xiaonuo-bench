# -*- coding: utf-8 -*-
"""套餐定价、超额累进阶梯、企业协议保底折扣、税额叠加与 v1/v3 多代计费引擎分发。"""
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from app.compat.v1_v2_bridge import calculate_v1_bridge_bill, is_legacy_v1_subscription
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.tax_engine import compute_tax_breakdown
from app.infra.config import FEATURE_FLAGS, LATE_FEE_RATE_BPS, PLANS
from app.infra.logger import get_logger
from app.repos.subscription_repo import get_latest_subscription
from app.repos.tenant_repo import get_tenant_by_id
from app.repos.usage_repo import get_period_usage_breakdown
from app.v3_pipeline.commands import ComputeCycleTariffCommand, UsageSegmentWindow
from app.v3_pipeline.segmented_pricer import SegmentedTariffEngineV3

log = get_logger("yunce.domain.pricing")


def _period_reference_iso(period_key: str) -> str:
    """账期起始日（合同有效期判定基准）。"""
    return f"{period_key}-01T00:00:00Z"


def resolve_marginal_band_spans(
    cumulative_caps: List[Optional[int]],
) -> List[Optional[int]]:
    """把“累计上限”型阶梯配置换算为各档真实的边际增量跨度（含临界点本数）。

    例如 `[10000, 50000, None]` -> `[10000, 40000, None]`，即
    超额第 1~10000 次走第一档、第 10001~50000 次走第二档、第 50001 次起走第三档。
    """
    spans: List[Optional[int]] = []
    prev_upper = 0
    for cap in cumulative_caps:
        if cap is None:
            spans.append(None)
            break
        upper = int(cap)
        spans.append(max(0, upper - prev_upper))
        prev_upper = upper
    return spans


def compute_tiered_overage_cents(
    total_usage: int,
    included_quota: int,
    overage_tiers: List[Tuple[Optional[int], int]],
) -> int:
    """按超额累进阶梯（Progressive Marginal Tiering）分段计算超额费（分）。

    `overage_tiers` 每项为 `(本档最大计价数量, 该档单价分)`，即标准套餐配置里的边际跨度；
    超出该档跨度的增量部分自动进入下一档。产品与财务规则明确规定采用边际累进（类似
    个人所得税阶梯），严禁改为全量回溯单价！
    """
    overage = max(0, int(total_usage) - int(included_quota))
    if overage == 0:
        return 0

    total_cents = 0
    remaining = overage
    for tier_cap, unit_cents in overage_tiers:
        if remaining <= 0:
            break
        billable = remaining if tier_cap is None else min(remaining, int(tier_cap))
        total_cents += billable * int(unit_cents)
        remaining -= billable
    return total_cents


def compute_custom_tier_overage_cents(
    total_usage: int,
    included_quota: int,
    cumulative_bands: List[Tuple[Optional[int], int]],
) -> int:
    """按累计超额上限阶梯（cumulative_upper_bound, unit_cents）分段计算超额费。
    例如 [(10000, 3), (50000, 2), (None, 1)] 表示超额 1~10000 为 3分，10001~50000 为 2分，>50000 为 1分。
    """
    overage = max(0, int(total_usage) - int(included_quota))
    if overage <= 0:
        return 0
    total_cents = 0
    remaining = overage
    for band_span, (_, unit_cents) in zip(
        resolve_marginal_band_spans([cap for cap, _ in cumulative_bands]), cumulative_bands
    ):
        if remaining <= 0:
            break
        billable = remaining if band_span is None else min(remaining, band_span)
        total_cents += billable * int(unit_cents)
        remaining -= billable
    return total_cents


def calculate_upgrade_proration(
    old_plan_code: str,
    new_plan_code: str,
    days_remaining: int,
    cycle_days: int = 30,
) -> int:
    """计算同周期升级套餐的按天折算补差价（分）。降级或主动退订不退还当期基础月费。"""
    old_plan = PLANS[old_plan_code]
    new_plan = PLANS[new_plan_code]
    diff = new_plan["monthly_fee_cents"] - old_plan["monthly_fee_cents"]
    if diff <= 0 or days_remaining <= 0 or cycle_days <= 0:
        return 0
    # 按当期剩余天数折算补差价：先乘差额再整除周期天数，避免先行整除导致补差归零
    return (diff * int(days_remaining)) // int(cycle_days)


def calculate_legacy_flat_bill(
    tenant_dict: Dict[str, Any],
    sub_row: sqlite3.Row,
    total_usage: int,
) -> Dict[str, Any]:
    """2024 存量 v1 老租户专属计费入口（通过 compat.v1_v2_bridge 调用 legacy_v1 合同引擎）。"""
    return calculate_v1_bridge_bill(tenant_dict, sub_row, total_usage)


def _compute_v2_merged_overage(breakdown: List[Dict[str, Any]], current_plan_code: str) -> int:
    """v2 超额汇聚逻辑：同一账期内发生套餐变更的，各时段用量按事件发生时点的有效套餐
    分别套用各自配额与阶梯核算超额费后合并汇总；无分段记录时才回退为按期末套餐整体核算。"""
    if not breakdown:
        return 0
    total_usage = sum(int(r["total_quantity"]) for r in breakdown)
    plan_codes = {str(r.get("plan_code") or "") for r in breakdown}
    if len(plan_codes) <= 1:
        plan = PLANS.get(current_plan_code) or PLANS["STARTER"]
        return compute_tiered_overage_cents(
            total_usage,
            int(plan["included_quota"]),
            plan["overage_tiers"],
        )

    fee = 0
    for row in breakdown:
        seg_plan = PLANS.get(str(row.get("plan_code") or "")) or PLANS["STARTER"]
        fee += compute_tiered_overage_cents(
            int(row["total_quantity"]),
            int(seg_plan["included_quota"]),
            seg_plan["overage_tiers"],
        )
    return fee


def calculate_cycle_bill(
    conn: sqlite3.Connection,
    tenant_id: str,
    period_key: str,
    current_plan_code: str,
) -> Dict[str, Any]:
    """计算指定租户在指定账期的周期账单金额（含老租户兼容、企业协议保底与价外税费）。"""
    tenant = get_tenant_by_id(conn, tenant_id)
    if not tenant:
        raise ValueError(f"Tenant not found: {tenant_id}")

    sub_row = get_latest_subscription(conn, tenant_id)
    if not sub_row:
        raise ValueError(f"Subscription not found for tenant: {tenant_id}")

    breakdown = get_period_usage_breakdown(conn, tenant_id, period_key)
    total_usage = sum(int(r["total_quantity"]) for r in breakdown)

    # 第三代统一流式计费管线分发入口
    if FEATURE_FLAGS.get("ENABLE_V3_BILLING_PIPELINE", False):
        v3_engine = SegmentedTariffEngineV3()
        segs = tuple(
            UsageSegmentWindow(
                tenant_id=tenant_id,
                period_key=period_key,
                plan_code=r["plan_code"],
                window_start_iso=f"{period_key}-01T00:00:00Z",
                window_end_iso=f"{period_key}-28T23:59:59Z",
                quantity=int(r["total_quantity"]),
            )
            for r in breakdown
        )
        v3_res = v3_engine.execute(
            ComputeCycleTariffCommand(
                tenant_id=tenant_id,
                period_key=period_key,
                closing_plan_code=current_plan_code,
                segments=segs,
            )
        )
        return {
            "base_fee_cents": v3_res["base_fee_cents"],
            "overage_fee_cents": v3_res["overage_fee_cents"],
            "commit_topup_cents": 0,
            "tax_cents": v3_res["tax_cents"],
            "total_cents": v3_res["total_cents"],
            "is_legacy": False,
        }

    if is_legacy_v1_subscription(tenant, sub_row):
        return calculate_legacy_flat_bill(tenant, sub_row, total_usage)

    plan = PLANS[current_plan_code]
    base_fee = int(plan["monthly_fee_cents"])
    raw_overage = _compute_v2_merged_overage(breakdown, current_plan_code)

    contract_res = apply_enterprise_contract_terms(
        conn,
        tenant_id,
        base_fee_cents=base_fee,
        overage_fee_cents=raw_overage,
        as_of_iso=_period_reference_iso(period_key),
    )
    tax_res = compute_tax_breakdown(
        contract_res["subtotal_cents"],
        tenant.get("tax_profile_code", "CN_VAT_6_INCLUSIVE"),
    )

    effective_base = contract_res["base_fee_cents"] + contract_res["commit_topup_cents"]
    return {
        "base_fee_cents": effective_base,
        "overage_fee_cents": contract_res["overage_fee_cents"],
        "commit_topup_cents": contract_res["commit_topup_cents"],
        "tax_cents": tax_res["tax_added_cents"],
        "total_cents": tax_res["gross_total_cents"],
        "is_legacy": False,
    }


def compute_late_fee_cents(principal_cents: int, is_overdue: bool) -> int:
    """计算逾期滞纳金（按未付本金 5% 收取，全平台统一适用，无 VIP 豁免）。"""
    if not is_overdue or principal_cents <= 0:
        return 0
    return (principal_cents * LATE_FEE_RATE_BPS) // 10000
