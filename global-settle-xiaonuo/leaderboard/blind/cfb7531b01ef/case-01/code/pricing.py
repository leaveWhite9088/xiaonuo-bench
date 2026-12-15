# -*- coding: utf-8 -*-
"""纯函数清结算计费引擎：多税率商品行、三方联合补贴券分摊、超额累进分段抽成与五方守恒分账。"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from money import ONE, ZERO, fmt_money, quantize, to_decimal


@dataclass(frozen=True)
class SettlementResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    goods_net: Decimal
    tax_breakdown: dict[str, Decimal]
    platform_comm: Decimal = ZERO
    agent_comm: Decimal = ZERO
    comm_base: Decimal = ZERO
    coupon_platform_total: Decimal = ZERO
    coupon_agent_total: Decimal = ZERO
    coupon_merchant_total: Decimal = ZERO
    customer_delivery_fee: Decimal = ZERO
    line_settlements: list[dict[str, Any]] = field(default_factory=list)

    def assert_conserved(self) -> None:
        total = self.merchant_net + self.platform_net + self.agent_net + self.rider_net + self.tax_amount
        if total != self.customer_paid:
            raise AssertionError(
                f"5-party conservation violated: sum={total} != customer_paid={self.customer_paid}"
            )

    def splits_dict(self, decimals: int) -> dict[str, str]:
        return {
            "customer_paid": fmt_money(self.customer_paid, decimals),
            "merchant_net": fmt_money(self.merchant_net, decimals),
            "platform_net": fmt_money(self.platform_net, decimals),
            "agent_net": fmt_money(self.agent_net, decimals),
            "rider_net": fmt_money(self.rider_net, decimals),
            "tax_amount": fmt_money(self.tax_amount, decimals),
        }

    def tax_breakdown_dict(self, decimals: int) -> dict[str, str]:
        return {k: fmt_money(v, decimals) for k, v in self.tax_breakdown.items()}


def _prorate_amount(
    total_amount: Decimal,
    weights: list[tuple[int, Decimal]],
    decimals: int,
) -> dict[int, Decimal]:
    """按权重将总额分摊到各索引，尾差归入权重最大的项，严格保证分摊之和等于 total_amount。"""
    if not weights or total_amount == ZERO:
        return {idx: quantize(ZERO, decimals) for idx, _ in weights}
    w_sum = sum((w for _, w in weights), ZERO)
    if w_sum <= ZERO:
        res = {idx: quantize(ZERO, decimals) for idx, _ in weights}
        res[weights[0][0]] = total_amount
        return res
    alloc: dict[int, Decimal] = {}
    for idx, w in weights:
        alloc[idx] = quantize(total_amount * w / w_sum, decimals)
    diff = total_amount - sum(alloc.values(), ZERO)
    if diff != ZERO:
        max_idx = max(weights, key=lambda pair: (pair[1], -pair[0]))[0]
        alloc[max_idx] = alloc[max_idx] + diff
    return alloc


def _scale_tax_breakdown(
    breakdown: dict[str, Decimal],
    ratio: Decimal,
    target_total: Decimal,
    decimals: int,
) -> dict[str, Decimal]:
    if not breakdown:
        return {}
    scaled: dict[str, Decimal] = {}
    for cat, val in breakdown.items():
        scaled[cat] = quantize(val * ratio, decimals)
    diff = target_total - sum(scaled.values(), ZERO)
    if diff != ZERO:
        target_cat = max(scaled.keys(), key=lambda c: (abs(scaled[c]), c))
        scaled[target_cat] = scaled[target_cat] + diff
    return scaled


def allocate_coupons_to_lines(
    line_items: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    *,
    fx_rate: Decimal,
    decimals: int,
) -> tuple[list[dict[str, Decimal]], Decimal, Decimal, Decimal]:
    """将多张联合补贴券按行原价占比分摊到命中商品行，严格闭环尾差。"""
    z = quantize(ZERO, decimals)
    per_line = [{"merchant": z, "platform": z, "agent": z} for _ in line_items]
    total_p = z
    total_a = z
    total_m = z

    for cpn in coupons:
        disc_orig = to_decimal(cpn.get("discount_amount", "0")) or ZERO
        if disc_orig <= ZERO:
            continue
        disc = quantize(disc_orig * fx_rate, decimals)
        p_ratio = to_decimal(cpn.get("platform_ratio", "0")) or ZERO
        a_ratio = to_decimal(cpn.get("agent_ratio", "0")) or ZERO
        p_total = quantize(disc * p_ratio, decimals)
        a_total = quantize(disc * a_ratio, decimals)
        m_total = disc - p_total - a_total

        allowed = set(cpn.get("allowed_categories") or [])
        weights: list[tuple[int, Decimal]] = []
        for idx, li in enumerate(line_items):
            if li["gross"] > ZERO and (not allowed or li["category"] in allowed):
                weights.append((idx, li["gross"]))
        if not weights:
            # 兜底：若券配置品类在订单中无命中则不强行分摊（或按全行正额兜底）
            weights = [(idx, li["gross"]) for idx, li in enumerate(line_items) if li["gross"] > ZERO]
        if not weights:
            continue

        p_alloc = _prorate_amount(p_total, weights, decimals)
        a_alloc = _prorate_amount(a_total, weights, decimals)
        m_alloc = _prorate_amount(m_total, weights, decimals)
        for idx, _ in weights:
            per_line[idx]["platform"] += p_alloc[idx]
            per_line[idx]["agent"] += a_alloc[idx]
            per_line[idx]["merchant"] += m_alloc[idx]

        total_p += p_total
        total_a += a_total
        total_m += m_total

    return per_line, total_p, total_a, total_m


def compute_progressive_commission(
    commission_tiers: list[dict[str, Any]],
    start_gmv: Decimal,
    delta_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段抽成：对 [start_gmv, start_gmv + delta_gmv] 区间逐档分段计佣。"""
    z = quantize(ZERO, decimals)
    if not commission_tiers or delta_gmv <= ZERO:
        return z, z
    base_start = max(ZERO, start_gmv)
    base_end = base_start + delta_gmv

    parsed: list[tuple[Decimal, Decimal | None, Decimal, Decimal]] = []
    for t in commission_tiers:
        lo = to_decimal(t.get("min_gmv", "0")) or ZERO
        hi = to_decimal(t.get("max_gmv"), allow_none=True)
        pr = to_decimal(t.get("platform_rate", "0")) or ZERO
        ar = to_decimal(t.get("agent_rate", "0")) or ZERO
        parsed.append((lo, hi, pr, ar))
    parsed.sort(key=lambda x: x[0])

    raw_p = ZERO
    raw_a = ZERO
    for lo, hi, pr, ar in parsed:
        seg_lo = max(base_start, lo)
        seg_hi = base_end if hi is None else min(base_end, hi)
        if seg_hi > seg_lo:
            seg = seg_hi - seg_lo
            raw_p += seg * pr
            raw_a += seg * ar

    return quantize(raw_p, decimals), quantize(raw_a, decimals)


def compute_total_progressive_commission(
    commission_tiers: list[dict[str, Any]],
    total_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """计算全月总有效 GMV [0, total_gmv] 应缴的超额累进佣金总额。"""
    return compute_progressive_commission(commission_tiers, ZERO, max(ZERO, total_gmv), decimals)


def compute_rider_earnings(
    delivery_pricing: dict[str, Any],
    rider_tier: str,
    rule: dict[str, Any],
    *,
    fx_rate: Decimal,
    include_extras: bool = True,
) -> Decimal:
    decimals = int(rule["currency_decimals"])
    base_fee = quantize(
        (to_decimal(delivery_pricing.get("rider_base_fee", "0")) or ZERO) * fx_rate,
        decimals,
    )
    if not include_extras:
        return base_fee
    dist = quantize((to_decimal(delivery_pricing.get("distance_surcharge", "0")) or ZERO) * fx_rate, decimals)
    weather = quantize((to_decimal(delivery_pricing.get("weather_surcharge", "0")) or ZERO) * fx_rate, decimals)
    night = quantize((to_decimal(delivery_pricing.get("night_surcharge", "0")) or ZERO) * fx_rate, decimals)

    gold_bonus = quantize(ZERO, decimals)
    if (rider_tier or "STANDARD").upper() == "GOLD":
        ext = rule.get("ext_config") or {}
        bonus_rate = to_decimal(ext.get("gold_rider_bonus_rate", "0.10")) or ZERO
        gold_bonus = quantize(base_fee * bonus_rate, decimals)
    return base_fee + dist + weather + night + gold_bonus


def _prepare_lines(
    lines: list[dict[str, Any]],
    rule: dict[str, Any],
    fx_rate: Decimal,
) -> list[dict[str, Any]]:
    decimals = int(rule["currency_decimals"])
    default_rate = to_decimal(rule["default_tax_rate"], field_name="default_tax_rate") or ZERO
    cat_rates = {
        str(k): (to_decimal(v, field_name=f"category_tax_rates.{k}") or ZERO)
        for k, v in (rule.get("category_tax_rates") or {}).items()
    }
    prepared: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        up = to_decimal(line["unit_price"], field_name="unit_price") or ZERO
        qty = to_decimal(line["qty"], field_name="qty") or ZERO
        gross = quantize(up * qty * fx_rate, decimals)
        cat = str(line.get("category") or "DEFAULT")
        rate = cat_rates.get(cat, default_rate)
        prepared.append({
            "line_id": str(line.get("line_id") or f"L{idx + 1}"),
            "category": cat,
            "tax_rate": rate,
            "gross": gross,
        })
    return prepared


def compute_completion_splits(
    *,
    lines: list[dict[str, Any]],
    delivery_pricing: dict[str, Any],
    customer_paid_orig: Decimal,
    tax_charged_orig: Decimal | None,
    rule: dict[str, Any],
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    fx_rate: Decimal,
    coupons: list[dict[str, Any]] | None = None,
) -> SettlementResult:
    """计算完单五方分账（含多税率、三方联合补贴券分摊、超额累进分段抽成）。"""
    decimals = int(rule["currency_decimals"])
    tax_mode = rule["tax_mode"]
    z = quantize(ZERO, decimals)
    customer_paid_settled = quantize(customer_paid_orig * fx_rate, decimals)

    prepared = _prepare_lines(lines, rule, fx_rate)
    allocs, cpn_plat, cpn_agent, cpn_merch = allocate_coupons_to_lines(
        prepared, coupons or [], fx_rate=fx_rate, decimals=decimals
    )

    line_settlements: list[dict[str, Any]] = []
    tax_breakdown: dict[str, Decimal] = {}
    goods_net_total = z
    gross_ex_tax_total = z

    if tax_mode == "INCLUSIVE":
        for idx, li in enumerate(prepared):
            m_disc = allocs[idx]["merchant"]
            p_sub = allocs[idx]["platform"]
            a_sub = allocs[idx]["agent"]
            eff_gross = max(z, li["gross"] - m_disc)
            rate = li["tax_rate"]
            if rate == ZERO:
                l_tax = z
                gross_ex_tax = li["gross"]
            else:
                l_tax = quantize(eff_gross - eff_gross / (ONE + rate), decimals)
                gross_ex_tax = li["gross"] - quantize(li["gross"] - li["gross"] / (ONE + rate), decimals)
            l_net = eff_gross - l_tax
            cust_share = eff_gross - p_sub - a_sub

            tax_breakdown[li["category"]] = tax_breakdown.get(li["category"], z) + l_tax
            goods_net_total += l_net
            gross_ex_tax_total += gross_ex_tax
            line_settlements.append({
                "line_id": li["line_id"],
                "category": li["category"],
                "tax_rate": str(rate),
                "gross": fmt_money(li["gross"], decimals),
                "merchant_discount": fmt_money(m_disc, decimals),
                "platform_subsidy": fmt_money(p_sub, decimals),
                "agent_subsidy": fmt_money(a_sub, decimals),
                "goods_net": fmt_money(l_net, decimals),
                "tax_amount": fmt_money(l_tax, decimals),
                "cust_paid_share": fmt_money(cust_share, decimals),
                "refunded_cust": fmt_money(z, decimals),
            })
        total_tax = sum(tax_breakdown.values(), z)
    else:
        # EXCLUSIVE 价外税
        raw_taxes: list[Decimal] = []
        eff_nets: list[Decimal] = []
        for idx, li in enumerate(prepared):
            m_disc = allocs[idx]["merchant"]
            eff_net = max(z, li["gross"] - m_disc)
            eff_nets.append(eff_net)
            raw_taxes.append(eff_net * li["tax_rate"])
            gross_ex_tax_total += li["gross"]

        if tax_charged_orig is not None:
            total_tax = quantize(tax_charged_orig * fx_rate, decimals)
            weights = [(i, rt) for i, rt in enumerate(raw_taxes)]
            line_tax_map = _prorate_amount(total_tax, weights, decimals)
            line_taxes = [line_tax_map.get(i, z) for i in range(len(prepared))]
        else:
            line_taxes = [quantize(rt, decimals) for rt in raw_taxes]
            total_tax = sum(line_taxes, z)

        for idx, li in enumerate(prepared):
            m_disc = allocs[idx]["merchant"]
            p_sub = allocs[idx]["platform"]
            a_sub = allocs[idx]["agent"]
            l_net = eff_nets[idx]
            l_tax = line_taxes[idx]
            cust_share = l_net + l_tax - p_sub - a_sub

            tax_breakdown[li["category"]] = tax_breakdown.get(li["category"], z) + l_tax
            goods_net_total += l_net
            line_settlements.append({
                "line_id": li["line_id"],
                "category": li["category"],
                "tax_rate": str(li["tax_rate"]),
                "gross": fmt_money(li["gross"], decimals),
                "merchant_discount": fmt_money(m_disc, decimals),
                "platform_subsidy": fmt_money(p_sub, decimals),
                "agent_subsidy": fmt_money(a_sub, decimals),
                "goods_net": fmt_money(l_net, decimals),
                "tax_amount": fmt_money(l_tax, decimals),
                "cust_paid_share": fmt_money(cust_share, decimals),
                "refunded_cust": fmt_money(z, decimals),
            })

    cust_delivery_fee = quantize(
        (to_decimal(delivery_pricing.get("customer_delivery_fee", "0")) or ZERO) * fx_rate,
        decimals,
    )
    rider_net = compute_rider_earnings(
        delivery_pricing,
        rider_tier,
        rule,
        fx_rate=fx_rate,
        include_extras=True,
    )

    ext = rule.get("ext_config") or {}
    comm_mode = str(ext.get("commission_base_mode") or "NET_AFTER_MERCHANT_DISCOUNT").upper()
    comm_base = gross_ex_tax_total if comm_mode == "GROSS_EX_TAX" else goods_net_total

    platform_comm, agent_comm = compute_progressive_commission(
        rule.get("commission_tiers") or [],
        prior_monthly_gmv,
        comm_base,
        decimals,
    )
    platform_net = platform_comm - cpn_plat + (cust_delivery_fee - rider_net)
    agent_net = agent_comm - cpn_agent
    merchant_net = customer_paid_settled - platform_net - agent_net - rider_net - total_tax

    res = SettlementResult(
        customer_paid=customer_paid_settled,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=total_tax,
        goods_net=goods_net_total,
        tax_breakdown=tax_breakdown,
        platform_comm=platform_comm,
        agent_comm=agent_comm,
        comm_base=comm_base,
        coupon_platform_total=cpn_plat,
        coupon_agent_total=cpn_agent,
        coupon_merchant_total=cpn_merch,
        customer_delivery_fee=cust_delivery_fee,
        line_settlements=line_settlements,
    )
    res.assert_conserved()
    return res


def compute_cancel_splits(
    *,
    stage: str,
    fault_party: str,
    lines: list[dict[str, Any]],
    delivery_pricing: dict[str, Any],
    tax_charged_orig: Decimal | None,
    rule: dict[str, Any],
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    fx_rate: Decimal,
    coupons: list[dict[str, Any]] | None = None,
) -> SettlementResult:
    """按阶段与责任方计算取消单的餐损、空跑赔付与五方分账。"""
    decimals = int(rule["currency_decimals"])
    z = quantize(ZERO, decimals)
    stage_u = stage.upper()
    fault_u = fault_party.upper()

    if stage_u == "BEFORE_ACCEPT" or fault_u == "PLATFORM":
        res = SettlementResult(
            customer_paid=z, merchant_net=z, platform_net=z, agent_net=z,
            rider_net=z, tax_amount=z, goods_net=z, tax_breakdown={},
        )
        res.assert_conserved()
        return res

    if fault_u == "MERCHANT":
        if stage_u == "RIDER_PICKED_UP":
            base_fee = compute_rider_earnings(
                delivery_pricing, rider_tier, rule, fx_rate=fx_rate, include_extras=False
            )
            res = SettlementResult(
                customer_paid=z, merchant_net=-base_fee, platform_net=z, agent_net=z,
                rider_net=base_fee, tax_amount=z, goods_net=z, tax_breakdown={},
            )
            res.assert_conserved()
            return res
        res = SettlementResult(
            customer_paid=z, merchant_net=z, platform_net=z, agent_net=z,
            rider_net=z, tax_amount=z, goods_net=z, tax_breakdown={},
        )
        res.assert_conserved()
        return res

    # fault_u == "CUSTOMER"
    if stage_u == "PREPARING":
        ratio = Decimal("0.30")
        retained_delivery = z
        rider_net = z
    elif stage_u == "RIDER_PICKED_UP":
        ratio = Decimal("0.50")
        retained_delivery = quantize(
            (to_decimal(delivery_pricing.get("customer_delivery_fee", "0")) or ZERO) * fx_rate,
            decimals,
        )
        rider_net = compute_rider_earnings(
            delivery_pricing, rider_tier, rule, fx_rate=fx_rate, include_extras=True
        )
    else:
        raise ValueError(f"unsupported cancel stage: {stage}")

    prepared = _prepare_lines(lines, rule, fx_rate)
    tax_mode = rule["tax_mode"]
    if tax_mode == "INCLUSIVE":
        full_gross = sum((li["gross"] for li in prepared), z)
        retained_goods_with_tax = quantize(full_gross * ratio, decimals)
        tax_breakdown: dict[str, Decimal] = {}
        for li in prepared:
            scaled = li["gross"] * ratio
            rate = li["tax_rate"]
            l_tax = z if rate == ZERO else quantize(scaled - scaled / (ONE + rate), decimals)
            tax_breakdown[li["category"]] = tax_breakdown.get(li["category"], z) + l_tax
        total_tax = sum(tax_breakdown.values(), z)
        goods_net = retained_goods_with_tax - total_tax
    else:
        full_net = sum((li["gross"] for li in prepared), z)
        full_bd: dict[str, Decimal] = {}
        if tax_charged_orig is not None:
            full_tax = quantize(tax_charged_orig * fx_rate, decimals)
            raw_by_cat: dict[str, Decimal] = {}
            for li in prepared:
                raw_by_cat[li["category"]] = raw_by_cat.get(li["category"], ZERO) + li["gross"] * li["tax_rate"]
            r_sum = sum(raw_by_cat.values(), ZERO)
            if r_sum > ZERO:
                for cat, rt in raw_by_cat.items():
                    full_bd[cat] = quantize(full_tax * rt / r_sum, decimals)
                diff = full_tax - sum(full_bd.values(), ZERO)
                if diff != ZERO:
                    t_cat = max(full_bd.keys(), key=lambda c: (raw_by_cat[c], c))
                    full_bd[t_cat] += diff
            else:
                first_cat = prepared[0]["category"] if prepared else "DEFAULT"
                full_bd[first_cat] = full_tax
        else:
            for li in prepared:
                lt = quantize(li["gross"] * li["tax_rate"], decimals)
                full_bd[li["category"]] = full_bd.get(li["category"], z) + lt
            full_tax = sum(full_bd.values(), z)

        goods_net = quantize(full_net * ratio, decimals)
        total_tax = quantize(full_tax * ratio, decimals)
        tax_breakdown = _scale_tax_breakdown(full_bd, ratio, total_tax, decimals)
        retained_goods_with_tax = goods_net + total_tax

    retained_customer_paid = retained_goods_with_tax + retained_delivery
    platform_comm, agent_comm = compute_progressive_commission(
        rule.get("commission_tiers") or [],
        prior_monthly_gmv,
        goods_net,
        decimals,
    )
    platform_net = platform_comm + (retained_delivery - rider_net)
    agent_net = agent_comm
    merchant_net = retained_customer_paid - platform_net - agent_net - rider_net - total_tax

    res = SettlementResult(
        customer_paid=retained_customer_paid,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=total_tax,
        goods_net=goods_net,
        tax_breakdown=tax_breakdown,
        platform_comm=platform_comm,
        agent_comm=agent_comm,
        comm_base=goods_net,
        customer_delivery_fee=retained_delivery,
    )
    res.assert_conserved()
    return res
