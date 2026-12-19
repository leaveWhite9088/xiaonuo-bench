# -*- coding: utf-8 -*-
"""纯函数清结算计费、三方联合券分摊、超额累进分段抽成与累计轧差退款引擎（纯 Decimal）。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from money import (
    ONE,
    ZERO,
    ValidationError,
    fmt_money,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
)


@dataclass(frozen=True)
class LineSettlement:
    line_id: str
    category: str
    orig_amount: Decimal       # 原商品行金额（含税价为含税原价，价外税为不含税原价，已折算结算币种）
    merch_discount: Decimal    # 商家自担折扣（冲减成交对价与税基）
    plat_discount: Decimal     # 平台补贴
    agent_discount: Decimal    # 代理补贴
    effective_gross: Decimal   # 扣减商家自担折扣后的含税成交总额（含税价=orig-merch_disc；价外税=net+tax）
    goods_net: Decimal         # 扣减商家自担折扣后的不含税商品净额
    gross_ex_tax: Decimal      # 未扣商家自担折扣的原价不含税商品额（供 GROSS_EX_TAX 模式使用）
    tax_amount: Decimal        # 本行税额
    customer_goods_paid: Decimal  # 顾客对该行实际支付金额（effective_gross - plat_disc - agent_disc）

    def to_dict(self, decimals: int) -> dict:
        return {
            "line_id": self.line_id,
            "category": self.category,
            "orig_amount": fmt_money(self.orig_amount, decimals),
            "merch_discount": fmt_money(self.merch_discount, decimals),
            "plat_discount": fmt_money(self.plat_discount, decimals),
            "agent_discount": fmt_money(self.agent_discount, decimals),
            "effective_gross": fmt_money(self.effective_gross, decimals),
            "goods_net": fmt_money(self.goods_net, decimals),
            "gross_ex_tax": fmt_money(self.gross_ex_tax, decimals),
            "tax_amount": fmt_money(self.tax_amount, decimals),
            "customer_goods_paid": fmt_money(self.customer_goods_paid, decimals),
        }

    @classmethod
    def from_dict(cls, d: dict) -> LineSettlement:
        return cls(
            line_id=str(d["line_id"]),
            category=str(d["category"]),
            orig_amount=to_decimal(d["orig_amount"]),
            merch_discount=to_decimal(d["merch_discount"]),
            plat_discount=to_decimal(d["plat_discount"]),
            agent_discount=to_decimal(d["agent_discount"]),
            effective_gross=to_decimal(d["effective_gross"]),
            goods_net=to_decimal(d["goods_net"]),
            gross_ex_tax=to_decimal(d["gross_ex_tax"]),
            tax_amount=to_decimal(d["tax_amount"]),
            customer_goods_paid=to_decimal(d["customer_goods_paid"]),
        )


@dataclass(frozen=True)
class GoodsTaxResult:
    goods_gross: Decimal
    goods_net: Decimal
    gross_ex_tax: Decimal
    tax_amount: Decimal
    tax_breakdown: dict[str, Decimal]
    line_settlements: list[LineSettlement]
    plat_coupon_total: Decimal
    agent_coupon_total: Decimal
    merch_coupon_total: Decimal


@dataclass(frozen=True)
class SplitResult:
    customer_paid: Decimal
    merchant_net: Decimal
    platform_net: Decimal
    agent_net: Decimal
    rider_net: Decimal
    tax_amount: Decimal
    goods_net: Decimal
    commission_base: Decimal
    platform_comm: Decimal
    agent_comm: Decimal
    plat_coupon: Decimal
    agent_coupon: Decimal
    merch_coupon: Decimal
    tax_breakdown: dict[str, Decimal]
    line_settlements: list[LineSettlement]
    gold_bonus: Decimal

    def to_splits_dict(self, decimals: int) -> dict[str, str]:
        return {
            "customer_paid": fmt_money(self.customer_paid, decimals),
            "merchant_net": fmt_money(self.merchant_net, decimals),
            "platform_net": fmt_money(self.platform_net, decimals),
            "agent_net": fmt_money(self.agent_net, decimals),
            "rider_net": fmt_money(self.rider_net, decimals),
            "tax_amount": fmt_money(self.tax_amount, decimals),
        }

    def to_tax_breakdown_dict(self, decimals: int) -> dict[str, str]:
        return {cat: fmt_money(val, decimals) for cat, val in self.tax_breakdown.items()}


def assert_five_party_conservation(split: SplitResult) -> None:
    """核心会计守恒不变量：商家 + 平台 + 代理 + 骑手 + 税款 == 顾客实付现金变动。"""
    total = split.merchant_net + split.platform_net + split.agent_net + split.rider_net + split.tax_amount
    if total != split.customer_paid:
        raise AssertionError(
            f"Five-party conservation violated: sum={total} != customer_paid={split.customer_paid} ({split})"
        )


# -------------------- 超额累进分段抽成引擎（Round 2 升级） --------------------

def _sorted_tiers(commission_tiers: list[dict]) -> list[tuple[Decimal, Decimal | None, Decimal, Decimal]]:
    parsed = []
    for t in commission_tiers or []:
        lo = to_non_negative_decimal(t.get("min_gmv", "0"), "min_gmv")
        hi_raw = t.get("max_gmv")
        hi = None if hi_raw is None else to_non_negative_decimal(hi_raw, "max_gmv")
        p_rate = to_non_negative_decimal(t.get("platform_rate", "0"), "platform_rate")
        a_rate = to_non_negative_decimal(t.get("agent_rate", "0"), "agent_rate")
        parsed.append((lo, hi, p_rate, a_rate))
    parsed.sort(key=lambda x: x[0])
    return parsed


def progressive_commission_cumulative_exact(
    commission_tiers: list[dict],
    total_gmv: Decimal,
) -> tuple[Decimal, Decimal]:
    """计算 [0, total_gmv) 区间精确（未舍入）的超额累进平台与代理累计佣金。"""
    if total_gmv <= ZERO or not commission_tiers:
        return ZERO, ZERO
    tiers = _sorted_tiers(commission_tiers)
    plat_total = ZERO
    agent_total = ZERO
    for lo, hi, p_rate, a_rate in tiers:
        if total_gmv <= lo:
            break
        upper = total_gmv if hi is None else min(total_gmv, hi)
        if upper > lo:
            width = upper - lo
            plat_total += width * p_rate
            agent_total += width * a_rate
    return plat_total, agent_total


def calculate_progressive_commission(
    commission_tiers: list[dict],
    prior_monthly_gmv: Decimal,
    order_base: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：按 [prior_monthly_gmv, prior_monthly_gmv + order_base) 逐档分段计佣。"""
    if order_base <= ZERO or not commission_tiers:
        z = quantize_money(ZERO, decimals)
        return z, z
    start = max(ZERO, prior_monthly_gmv)
    end = start + order_base
    p_end, a_end = progressive_commission_cumulative_exact(commission_tiers, end)
    p_start, a_start = progressive_commission_cumulative_exact(commission_tiers, start)
    return quantize_money(p_end - p_start, decimals), quantize_money(a_end - a_start, decimals)


# -------------------- 三方联合优惠券与多税率商品行分摊 --------------------

def split_coupon_shares(
    discount_amount: Decimal,
    platform_ratio: Decimal,
    agent_ratio: Decimal,
    merchant_ratio: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal, Decimal]:
    """将单张券折扣按三方出资比例拆分为精确量化金额，确保三者之和严格等于 discount_amount。"""
    total = quantize_money(discount_amount, decimals)
    if total == ZERO:
        z = quantize_money(ZERO, decimals)
        return z, z, z
    p = quantize_money(total * platform_ratio, decimals)
    a = quantize_money(total * agent_ratio, decimals)
    m = quantize_money(total * merchant_ratio, decimals)
    diff = total - (p + a + m)
    if diff != ZERO:
        # 尾差归入出资比例最大的一方（保证零比例方不会意外被分到尾差）
        ratios = [("p", platform_ratio), ("a", agent_ratio), ("m", merchant_ratio)]
        largest = max(ratios, key=lambda x: x[1])[0]
        if largest == "p":
            p += diff
        elif largest == "a":
            a += diff
        else:
            m += diff
    return p, a, m


def _allocate_amount_by_weights(
    total: Decimal,
    indices: list[int],
    weights: list[Decimal],
    decimals: int,
) -> dict[int, Decimal]:
    """按权重将 total 分摊至 indices，尾差归入最大权重项，保证分摊之和严格等于 total。"""
    z = quantize_money(ZERO, decimals)
    if not indices or total == ZERO:
        return {i: z for i in indices}
    w_sum = sum((weights[i] for i in indices), ZERO)
    if w_sum <= ZERO:
        out = {i: z for i in indices}
        out[indices[0]] = total
        return out
    largest_idx = max(indices, key=lambda i: weights[i])
    out: dict[int, Decimal] = {}
    running = ZERO
    for i in indices:
        if i == largest_idx:
            continue
        share = quantize_money(total * weights[i] / w_sum, decimals)
        out[i] = share
        running += share
    out[largest_idx] = quantize_money(total - running, decimals)
    return out


def _allocate_proportional_map(
    target_total: Decimal,
    primary_weights: dict[str, Decimal],
    fallback_weights: dict[str, Decimal],
    decimals: int,
) -> dict[str, Decimal]:
    cats = list(primary_weights.keys())
    if not cats:
        return {}
    weights = primary_weights if sum(primary_weights.values(), ZERO) > ZERO else fallback_weights
    w_sum = sum(weights.values(), ZERO)
    if w_sum <= ZERO:
        out = {c: quantize_money(ZERO, decimals) for c in cats}
        out[cats[0]] = target_total
        return out

    allocated: dict[str, Decimal] = {}
    running = ZERO
    largest_cat = max(cats, key=lambda c: weights.get(c, ZERO))
    for c in cats:
        if c == largest_cat:
            continue
        share = quantize_money(target_total * weights.get(c, ZERO) / w_sum, decimals)
        allocated[c] = share
        running += share
    allocated[largest_cat] = quantize_money(target_total - running, decimals)
    return {c: allocated[c] for c in cats}


def compute_goods_and_tax(
    lines: list[dict],
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    decimals: int,
    coupons: list[dict] | None = None,
    tax_charged_override: Decimal | None = None,
    retention_ratio: Decimal = ONE,
    fx_rate: Decimal = ONE,
) -> GoodsTaxResult:
    """按商品行品类税率与三方联合优惠券分摊计算不含税净额、税额与逐行明细。"""
    mode = (tax_mode or "INCLUSIVE").upper()
    z = quantize_money(ZERO, decimals)

    n = len(lines)
    orig_amounts: list[Decimal] = []
    line_ids: list[str] = []
    line_cats: list[str] = []
    line_rates: list[Decimal] = []

    for i, line in enumerate(lines):
        lid = str(line.get("line_id") or f"L{i + 1}")
        cat = str(line.get("category") or "DEFAULT")
        rate = category_tax_rates.get(cat, default_tax_rate)
        unit_price = to_non_negative_decimal(line.get("unit_price"), "unit_price")
        qty = Decimal(int(line.get("qty")))
        amt = quantize_money(unit_price * qty * fx_rate * retention_ratio, decimals)
        line_ids.append(lid)
        line_cats.append(cat)
        line_rates.append(rate)
        orig_amounts.append(amt)

    # 逐券按 allowed_categories 在正金额商品行间按行原价占比分摊（确保尾差闭合）
    merch_discs = [z] * n
    plat_discs = [z] * n
    agent_discs = [z] * n
    plat_cpn_total = z
    agent_cpn_total = z
    merch_cpn_total = z

    for cpn in coupons or []:
        disc_raw = to_non_negative_decimal(cpn.get("discount_amount", "0"), "discount_amount")
        disc_scaled = quantize_money(disc_raw * fx_rate * retention_ratio, decimals)
        if disc_scaled <= ZERO:
            continue
        p_r = to_non_negative_decimal(cpn.get("platform_ratio", "0"), "platform_ratio")
        a_r = to_non_negative_decimal(cpn.get("agent_ratio", "0"), "agent_ratio")
        m_r = to_non_negative_decimal(cpn.get("merchant_ratio", "0"), "merchant_ratio")
        p_amt, a_amt, m_amt = split_coupon_shares(disc_scaled, p_r, a_r, m_r, decimals)

        allowed = cpn.get("allowed_categories") or []
        allowed_set = {str(c) for c in allowed} if allowed else None
        eligible = [
            i for i in range(n)
            if orig_amounts[i] > ZERO and (allowed_set is None or line_cats[i] in allowed_set)
        ]
        if not eligible:
            # 兜底：若没有命中限定品类但订单带了该券，退回全部正金额商品行
            eligible = [i for i in range(n) if orig_amounts[i] > ZERO]
        if not eligible:
            continue

        p_alloc = _allocate_amount_by_weights(p_amt, eligible, orig_amounts, decimals)
        a_alloc = _allocate_amount_by_weights(a_amt, eligible, orig_amounts, decimals)
        m_alloc = _allocate_amount_by_weights(m_amt, eligible, orig_amounts, decimals)

        for i in eligible:
            plat_discs[i] += p_alloc[i]
            agent_discs[i] += a_alloc[i]
            merch_discs[i] += m_alloc[i]
        plat_cpn_total += p_amt
        agent_cpn_total += a_amt
        merch_cpn_total += m_amt

    tax_breakdown: dict[str, Decimal] = {}
    net_by_cat: dict[str, Decimal] = {}
    line_taxes: list[Decimal] = []
    line_nets: list[Decimal] = []
    line_eff_grosses: list[Decimal] = []
    line_gross_ex_taxes: list[Decimal] = []

    for i in range(n):
        cat = line_cats[i]
        rate = line_rates[i]
        orig = orig_amounts[i]
        m_d = merch_discs[i]

        if mode == "INCLUSIVE":
            # 原价不含税基数（供 GROSS_EX_TAX 模式）
            orig_tax_base = quantize_money(orig * rate / (ONE + rate), decimals) if rate > ZERO else z
            gross_ex_tax = orig - orig_tax_base
            # 商家自担折扣冲减成交对价后剥离内含税
            eff_gross = max(z, orig - m_d)
            line_tax = quantize_money(eff_gross * rate / (ONE + rate), decimals) if rate > ZERO else z
            line_net = eff_gross - line_tax
        else:
            gross_ex_tax = orig
            line_net = max(z, orig - m_d)
            line_tax = quantize_money(line_net * rate, decimals) if rate > ZERO else z
            eff_gross = line_net + line_tax

        line_taxes.append(line_tax)
        line_nets.append(line_net)
        line_eff_grosses.append(eff_gross)
        line_gross_ex_taxes.append(gross_ex_tax)

        tax_breakdown[cat] = tax_breakdown.get(cat, z) + line_tax
        net_by_cat[cat] = net_by_cat.get(cat, ZERO) + line_net

    total_tax = sum(line_taxes, z)
    total_net = sum(line_nets, z)
    total_eff_gross = sum(line_eff_grosses, z)
    total_gross_ex_tax = sum(line_gross_ex_taxes, z)

    # 价外税且显式传入 tax_charged 时优先采信外部实收税额，并按比例闭合到各行与各品类
    if mode == "EXCLUSIVE" and tax_charged_override is not None:
        target_tax = quantize_money(tax_charged_override * fx_rate * retention_ratio, decimals)
        if target_tax != total_tax:
            w_list = line_taxes if sum(line_taxes, ZERO) > ZERO else line_nets
            re_alloc = _allocate_amount_by_weights(target_tax, list(range(n)), w_list, decimals)
            tax_breakdown = {c: z for c in tax_breakdown}
            for i in range(n):
                line_taxes[i] = re_alloc[i]
                line_eff_grosses[i] = line_nets[i] + line_taxes[i]
                tax_breakdown[line_cats[i]] = tax_breakdown.get(line_cats[i], z) + line_taxes[i]
            total_tax = target_tax
            total_eff_gross = total_net + total_tax

    line_settlements: list[LineSettlement] = []
    for i in range(n):
        cust_goods = quantize_money(line_eff_grosses[i] - plat_discs[i] - agent_discs[i], decimals)
        line_settlements.append(
            LineSettlement(
                line_id=line_ids[i],
                category=line_cats[i],
                orig_amount=orig_amounts[i],
                merch_discount=merch_discs[i],
                plat_discount=plat_discs[i],
                agent_discount=agent_discs[i],
                effective_gross=line_eff_grosses[i],
                goods_net=line_nets[i],
                gross_ex_tax=line_gross_ex_taxes[i],
                tax_amount=line_taxes[i],
                customer_goods_paid=cust_goods,
            )
        )

    return GoodsTaxResult(
        goods_gross=quantize_money(total_eff_gross, decimals),
        goods_net=quantize_money(total_net, decimals),
        gross_ex_tax=quantize_money(total_gross_ex_tax, decimals),
        tax_amount=quantize_money(total_tax, decimals),
        tax_breakdown={k: quantize_money(v, decimals) for k, v in tax_breakdown.items()},
        line_settlements=line_settlements,
        plat_coupon_total=quantize_money(plat_cpn_total, decimals),
        agent_coupon_total=quantize_money(agent_cpn_total, decimals),
        merch_coupon_total=quantize_money(merch_cpn_total, decimals),
    )


def compute_delivery_components(
    delivery_pricing: dict,
    rider_tier: str,
    ext_config: dict,
    decimals: int,
    fx_rate: Decimal = ONE,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """返回 (customer_delivery_fee, rider_base_fee, gold_bonus, full_rider_net)。"""
    cust_fee = quantize_money(
        to_non_negative_decimal(delivery_pricing.get("customer_delivery_fee", "0"), "customer_delivery_fee") * fx_rate,
        decimals,
    )
    base_fee = quantize_money(
        to_non_negative_decimal(delivery_pricing.get("rider_base_fee", "0"), "rider_base_fee") * fx_rate,
        decimals,
    )
    dist_fee = quantize_money(
        to_non_negative_decimal(delivery_pricing.get("distance_surcharge", "0"), "distance_surcharge") * fx_rate,
        decimals,
    )
    weather_fee = quantize_money(
        to_non_negative_decimal(delivery_pricing.get("weather_surcharge", "0"), "weather_surcharge") * fx_rate,
        decimals,
    )
    night_fee = quantize_money(
        to_non_negative_decimal(delivery_pricing.get("night_surcharge", "0"), "night_surcharge") * fx_rate,
        decimals,
    )

    gold_bonus = quantize_money(ZERO, decimals)
    if (rider_tier or "STANDARD").upper() == "GOLD":
        raw_bonus_rate = (ext_config or {}).get("gold_rider_bonus_rate", "0.10")
        bonus_rate = to_non_negative_decimal(raw_bonus_rate, "gold_rider_bonus_rate")
        gold_bonus = quantize_money(base_fee * bonus_rate, decimals)

    full_rider_net = quantize_money(base_fee + dist_fee + weather_fee + night_fee + gold_bonus, decimals)
    return cust_fee, base_fee, gold_bonus, full_rider_net


def calculate_completion_split(
    *,
    lines: list[dict],
    delivery_pricing: dict,
    customer_paid_order: Decimal,
    tax_charged_override: Decimal | None,
    rule: dict,
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    coupons: list[dict] | None = None,
    fx_rate: Decimal = ONE,
) -> SplitResult:
    """计算完单五方分账（含多税率、三方联合券与超额累进分段抽成）。"""
    decimals = int(rule["currency_decimals"])
    ext_cfg = rule.get("ext_config") or {}
    default_tax_rate = to_non_negative_decimal(rule["default_tax_rate"], "default_tax_rate")
    cat_rates = {k: to_non_negative_decimal(v, f"category_tax_rates.{k}") for k, v in rule["category_tax_rates"].items()}

    gt = compute_goods_and_tax(
        lines=lines,
        tax_mode=rule["tax_mode"],
        default_tax_rate=default_tax_rate,
        category_tax_rates=cat_rates,
        decimals=decimals,
        coupons=coupons,
        tax_charged_override=tax_charged_override,
        retention_ratio=ONE,
        fx_rate=fx_rate,
    )
    cust_deliv, _base_fee, gold_bonus, rider_net = compute_delivery_components(
        delivery_pricing=delivery_pricing,
        rider_tier=rider_tier,
        ext_config=ext_cfg,
        decimals=decimals,
        fx_rate=fx_rate,
    )

    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_COUPON").upper()
    comm_base = gt.gross_ex_tax if comm_base_mode == "GROSS_EX_TAX" else gt.goods_net

    platform_comm, agent_comm = calculate_progressive_commission(
        rule["commission_tiers"], prior_monthly_gmv, comm_base, decimals
    )

    customer_paid_settled = quantize_money(customer_paid_order * fx_rate, decimals)
    platform_net = quantize_money(platform_comm - gt.plat_coupon_total + cust_deliv - rider_net, decimals)
    agent_net = quantize_money(agent_comm - gt.agent_coupon_total, decimals)
    merchant_net = quantize_money(
        customer_paid_settled - gt.tax_amount - platform_net - agent_net - rider_net,
        decimals,
    )

    res = SplitResult(
        customer_paid=customer_paid_settled,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_net,
        rider_net=rider_net,
        tax_amount=gt.tax_amount,
        goods_net=gt.goods_net,
        commission_base=comm_base,
        platform_comm=platform_comm,
        agent_comm=agent_comm,
        plat_coupon=gt.plat_coupon_total,
        agent_coupon=gt.agent_coupon_total,
        merch_coupon=gt.merch_coupon_total,
        tax_breakdown=gt.tax_breakdown,
        line_settlements=gt.line_settlements,
        gold_bonus=gold_bonus,
    )
    assert_five_party_conservation(res)
    return res


def calculate_cancellation_split(
    *,
    stage: str,
    fault_party: str,
    lines: list[dict],
    delivery_pricing: dict,
    tax_charged_override: Decimal | None,
    rule: dict,
    rider_tier: str,
    prior_monthly_gmv: Decimal,
    coupons: list[dict] | None = None,
    fx_rate: Decimal = ONE,
) -> SplitResult:
    """计算取消订单的餐损扣留与空跑赔付五方分账。"""
    decimals = int(rule["currency_decimals"])
    ext_cfg = rule.get("ext_config") or {}
    z = quantize_money(ZERO, decimals)
    st = stage.upper()
    fp = fault_party.upper()

    cats = [str(line.get("category") or "DEFAULT") for line in lines]
    zero_breakdown = {c: z for c in dict.fromkeys(cats)}

    if st == "BEFORE_ACCEPT" or fp == "PLATFORM":
        res = SplitResult(z, z, z, z, z, z, z, z, z, z, z, z, z, zero_breakdown, [], z)
        assert_five_party_conservation(res)
        return res

    cust_deliv, base_fee, gold_bonus, full_rider_net = compute_delivery_components(
        delivery_pricing=delivery_pricing,
        rider_tier=rider_tier,
        ext_config=ext_cfg,
        decimals=decimals,
        fx_rate=fx_rate,
    )

    if fp == "MERCHANT":
        if st == "RIDER_PICKED_UP":
            res = SplitResult(
                customer_paid=z,
                merchant_net=quantize_money(-base_fee, decimals),
                platform_net=z,
                agent_net=z,
                rider_net=base_fee,
                tax_amount=z,
                goods_net=z,
                commission_base=z,
                platform_comm=z,
                agent_comm=z,
                plat_coupon=z,
                agent_coupon=z,
                merch_coupon=z,
                tax_breakdown=zero_breakdown,
                line_settlements=[],
                gold_bonus=z,
            )
            assert_five_party_conservation(res)
            return res
        res = SplitResult(z, z, z, z, z, z, z, z, z, z, z, z, z, zero_breakdown, [], z)
        assert_five_party_conservation(res)
        return res

    if fp == "CUSTOMER":
        if st == "PREPARING":
            ratio = Decimal("0.30")
            retained_deliv = z
            rider_net = z
            applied_gold_bonus = z
        elif st == "RIDER_PICKED_UP":
            ratio = Decimal("0.50")
            retained_deliv = cust_deliv
            rider_net = full_rider_net
            applied_gold_bonus = gold_bonus
        else:
            res = SplitResult(z, z, z, z, z, z, z, z, z, z, z, z, z, zero_breakdown, [], z)
            assert_five_party_conservation(res)
            return res

        default_tax_rate = to_non_negative_decimal(rule["default_tax_rate"], "default_tax_rate")
        cat_rates = {k: to_non_negative_decimal(v, f"category_tax_rates.{k}") for k, v in rule["category_tax_rates"].items()}
        gt = compute_goods_and_tax(
            lines=lines,
            tax_mode=rule["tax_mode"],
            default_tax_rate=default_tax_rate,
            category_tax_rates=cat_rates,
            decimals=decimals,
            coupons=coupons,
            tax_charged_override=tax_charged_override,
            retention_ratio=ratio,
            fx_rate=fx_rate,
        )
        comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_COUPON").upper()
        comm_base = gt.gross_ex_tax if comm_base_mode == "GROSS_EX_TAX" else gt.goods_net

        platform_comm, agent_comm = calculate_progressive_commission(
            rule["commission_tiers"], prior_monthly_gmv, comm_base, decimals
        )
        customer_retained = quantize_money(
            gt.goods_gross - gt.plat_coupon_total - gt.agent_coupon_total + retained_deliv,
            decimals,
        )
        platform_net = quantize_money(platform_comm - gt.plat_coupon_total + retained_deliv - rider_net, decimals)
        agent_net = quantize_money(agent_comm - gt.agent_coupon_total, decimals)
        merchant_net = quantize_money(
            customer_retained - gt.tax_amount - platform_net - agent_net - rider_net,
            decimals,
        )
        res = SplitResult(
            customer_paid=customer_retained,
            merchant_net=merchant_net,
            platform_net=platform_net,
            agent_net=agent_net,
            rider_net=rider_net,
            tax_amount=gt.tax_amount,
            goods_net=gt.goods_net,
            commission_base=comm_base,
            platform_comm=platform_comm,
            agent_comm=agent_comm,
            plat_coupon=gt.plat_coupon_total,
            agent_coupon=gt.agent_coupon_total,
            merch_coupon=gt.merch_coupon_total,
            tax_breakdown=gt.tax_breakdown,
            line_settlements=gt.line_settlements,
            gold_bonus=applied_gold_bonus,
        )
        assert_five_party_conservation(res)
        return res

    raise ValidationError(f"Unsupported fault_party={fault_party!r} stage={stage!r}")


# -------------------- 多次部分售后退款累计轧差引擎（零尾差归零） --------------------

@dataclass(frozen=True)
class RefundCalculation:
    merchant_delta: Decimal
    platform_delta: Decimal
    agent_delta: Decimal
    rider_delta: Decimal
    tax_delta: Decimal
    customer_cash_delta: Decimal
    tax_breakdown_delta: dict[str, Decimal]
    new_cum_lines_refunded: dict[str, Decimal]
    new_cum_goods_net_rev: Decimal
    new_cum_comm_base_rev: Decimal
    new_cum_plat_comm_rev: Decimal
    new_cum_agent_comm_rev: Decimal
    new_cum_plat_cpn_rev: Decimal
    new_cum_agent_cpn_rev: Decimal
    new_cum_tax_rev: Decimal
    new_cum_delivery_rev: Decimal
    new_cum_aborted_delivery_rev: Decimal
    new_cum_rider_clawback: Decimal


def calculate_refund_split(
    *,
    reason: str,
    decimals: int,
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    orig_customer_paid: Decimal,
    orig_delivery_fee: Decimal,
    orig_rider_net: Decimal,
    orig_goods_net: Decimal,
    orig_comm_base: Decimal,
    orig_plat_comm: Decimal,
    orig_agent_comm: Decimal,
    orig_plat_cpn: Decimal,
    orig_agent_cpn: Decimal,
    orig_tax_total: Decimal,
    line_settlements: list[LineSettlement],
    prev_total_refunded: Decimal,
    prev_cum_lines_refunded: dict[str, Decimal],
    prev_cum_goods_net_rev: Decimal,
    prev_cum_comm_base_rev: Decimal,
    prev_cum_plat_comm_rev: Decimal,
    prev_cum_agent_comm_rev: Decimal,
    prev_cum_plat_cpn_rev: Decimal,
    prev_cum_agent_cpn_rev: Decimal,
    prev_cum_tax_rev: Decimal,
    prev_cum_delivery_rev: Decimal,
    prev_cum_aborted_delivery_rev: Decimal,
    prev_cum_rider_clawback: Decimal,
    line_refunds_req: list[dict],
    refund_delivery_req: Decimal,
    refund_tax_override: Decimal | None,
    total_refund_to_customer: Decimal,
) -> RefundCalculation:
    """累计轧差法计算本次部分/全额退款五方变动，确保满退 100% 时五方精确归零无尾差。"""
    z = quantize_money(ZERO, decimals)
    rsn = reason.upper()

    # 1. GOODWILL（平台客服关怀赔付）：商家、代理、骑手、税款均不动，平台全额承担
    if rsn == "GOODWILL":
        return RefundCalculation(
            merchant_delta=z,
            platform_delta=quantize_money(-total_refund_to_customer, decimals),
            agent_delta=z,
            rider_delta=z,
            tax_delta=z,
            customer_cash_delta=quantize_money(-total_refund_to_customer, decimals),
            tax_breakdown_delta={},
            new_cum_lines_refunded=dict(prev_cum_lines_refunded),
            new_cum_goods_net_rev=prev_cum_goods_net_rev,
            new_cum_comm_base_rev=prev_cum_comm_base_rev,
            new_cum_plat_comm_rev=prev_cum_plat_comm_rev,
            new_cum_agent_comm_rev=prev_cum_agent_comm_rev,
            new_cum_plat_cpn_rev=prev_cum_plat_cpn_rev,
            new_cum_agent_cpn_rev=prev_cum_agent_cpn_rev,
            new_cum_tax_rev=prev_cum_tax_rev,
            new_cum_delivery_rev=prev_cum_delivery_rev,
            new_cum_aborted_delivery_rev=prev_cum_aborted_delivery_rev,
            new_cum_rider_clawback=prev_cum_rider_clawback,
        )

    goods_refund_gross = quantize_money(total_refund_to_customer - refund_delivery_req, decimals)
    if goods_refund_gross < ZERO:
        raise ValidationError("refund_delivery_amount exceeds total_refund_to_customer")

    line_map = {ls.line_id: ls for ls in line_settlements}
    new_cum_lines = {ls.line_id: prev_cum_lines_refunded.get(ls.line_id, z) for ls in line_settlements}

    # 2. 解析本次各商品行对应的顾客商品实付退额
    if goods_refund_gross > ZERO:
        if line_refunds_req:
            req_by_line: dict[str, Decimal] = {}
            for item in line_refunds_req:
                lid = str(item.get("line_id") or "")
                if lid not in line_map:
                    raise ValidationError(f"Unknown line_id in line_refunds: {lid}")
                amt = quantize_money(to_non_negative_decimal(item.get("refund_amount", "0"), "refund_amount"), decimals)
                req_by_line[lid] = req_by_line.get(lid, z) + amt
            sum_req = sum(req_by_line.values(), z)

            if tax_mode.upper() == "EXCLUSIVE" and sum_req < goods_refund_gross:
                # 价外税且 line_refunds 传入的是不含税行退额：将税额增量配回对应行
                tax_extra = goods_refund_gross - sum_req
                lids = list(req_by_line.keys())
                est_taxes = [
                    quantize_money(
                        req_by_line[lid] * category_tax_rates.get(line_map[lid].category, default_tax_rate),
                        decimals,
                    )
                    for lid in lids
                ]
                tax_alloc = _allocate_amount_by_weights(tax_extra, list(range(len(lids))), est_taxes, decimals)
                for idx, lid in enumerate(lids):
                    new_cum_lines[lid] = quantize_money(new_cum_lines[lid] + req_by_line[lid] + tax_alloc[idx], decimals)
            else:
                # 含税价或已含税行退额
                for lid, amt in req_by_line.items():
                    new_cum_lines[lid] = quantize_money(new_cum_lines[lid] + amt, decimals)
                # 若存在微小差额且显式提供了 goods_refund_gross，校验一致性
                if sum_req != goods_refund_gross and abs(sum_req - goods_refund_gross) <= Decimal("0.02"):
                    largest_lid = max(req_by_line.keys(), key=lambda k: req_by_line[k])
                    new_cum_lines[largest_lid] = quantize_money(
                        new_cum_lines[largest_lid] + (goods_refund_gross - sum_req), decimals
                    )
        else:
            # 未指定 line_refunds：按各行剩余可退商品实付额等比分配
            rem_weights = [max(z, ls.customer_goods_paid - new_cum_lines[ls.line_id]) for ls in line_settlements]
            total_rem = sum(rem_weights, z)
            if goods_refund_gross > total_rem:
                raise ValidationError(
                    f"Goods refund {goods_refund_gross} exceeds remaining refundable goods {total_rem}"
                )
            alloc = _allocate_amount_by_weights(
                goods_refund_gross, list(range(len(line_settlements))), rem_weights, decimals
            )
            for idx, ls in enumerate(line_settlements):
                new_cum_lines[ls.line_id] = quantize_money(new_cum_lines[ls.line_id] + alloc[idx], decimals)

    # 校验单行不超退
    for ls in line_settlements:
        if new_cum_lines[ls.line_id] > ls.customer_goods_paid:
            raise ValidationError(
                f"Line {ls.line_id} cumulative refund {new_cum_lines[ls.line_id]} exceeds paid {ls.customer_goods_paid}"
            )

    # 3. 按逐行累计退还比例重算累计税额、累计净额与累计补贴回冲（确保满退精确归零）
    prev_tax_by_cat: dict[str, Decimal] = {}
    new_tax_by_cat: dict[str, Decimal] = {}
    new_cum_tax = z
    new_cum_goods_net = z
    new_cum_plat_cpn = z
    new_cum_agent_cpn = z

    all_goods_fully_refunded = all(new_cum_lines[ls.line_id] == ls.customer_goods_paid for ls in line_settlements)

    for ls in line_settlements:
        prev_amt = prev_cum_lines_refunded.get(ls.line_id, z)
        new_amt = new_cum_lines[ls.line_id]
        denom = ls.customer_goods_paid

        if denom <= ZERO:
            p_tax = n_tax = z
            n_plat_cpn = n_agent_cpn = n_net = z
        else:
            if prev_amt >= denom:
                p_tax = ls.tax_amount
            else:
                p_tax = quantize_money(ls.tax_amount * prev_amt / denom, decimals)

            if new_amt >= denom:
                n_tax = ls.tax_amount
                n_plat_cpn = ls.plat_discount
                n_agent_cpn = ls.agent_discount
                n_net = ls.goods_net
            else:
                ratio = new_amt / denom
                n_tax = quantize_money(ls.tax_amount * ratio, decimals)
                n_plat_cpn = quantize_money(ls.plat_discount * ratio, decimals)
                n_agent_cpn = quantize_money(ls.agent_discount * ratio, decimals)
                n_net = quantize_money(new_amt + n_plat_cpn + n_agent_cpn - n_tax, decimals)

        prev_tax_by_cat[ls.category] = prev_tax_by_cat.get(ls.category, z) + p_tax
        new_tax_by_cat[ls.category] = new_tax_by_cat.get(ls.category, z) + n_tax
        new_cum_tax += n_tax
        new_cum_goods_net += n_net
        new_cum_plat_cpn += n_plat_cpn
        new_cum_agent_cpn += n_agent_cpn

    if all_goods_fully_refunded:
        new_cum_tax = orig_tax_total
        new_cum_goods_net = orig_goods_net
        new_cum_plat_cpn = orig_plat_cpn
        new_cum_agent_cpn = orig_agent_cpn

    if refund_tax_override is not None and not all_goods_fully_refunded:
        delta_tax_mag = quantize_money(refund_tax_override, decimals)
        new_cum_tax = min(orig_tax_total, quantize_money(prev_cum_tax_rev + delta_tax_mag, decimals))

    delta_tax_mag = quantize_money(new_cum_tax - prev_cum_tax_rev, decimals)
    d_tax = quantize_money(-delta_tax_mag, decimals)

    # 品类税额变动明细（闭合至 d_tax）
    raw_cat_deltas = {
        cat: quantize_money(new_tax_by_cat.get(cat, z) - prev_tax_by_cat.get(cat, z), decimals)
        for cat in dict.fromkeys(ls.category for ls in line_settlements)
    }
    if sum(raw_cat_deltas.values(), z) != delta_tax_mag and raw_cat_deltas:
        raw_cat_deltas = _allocate_proportional_map(delta_tax_mag, raw_cat_deltas, new_tax_by_cat, decimals)
    tax_breakdown_delta = {cat: quantize_money(-val, decimals) for cat, val in raw_cat_deltas.items() if val != ZERO}

    # 4. 累计轧差佣金回冲
    if all_goods_fully_refunded:
        new_cum_plat_comm = orig_plat_comm
        new_cum_agent_comm = orig_agent_comm
        new_cum_comm_base = orig_comm_base
    elif orig_goods_net > ZERO:
        g_ratio = new_cum_goods_net / orig_goods_net
        new_cum_plat_comm = quantize_money(orig_plat_comm * g_ratio, decimals)
        new_cum_agent_comm = quantize_money(orig_agent_comm * g_ratio, decimals)
        new_cum_comm_base = quantize_money(orig_comm_base * g_ratio, decimals)
    else:
        new_cum_plat_comm = new_cum_agent_comm = new_cum_comm_base = z

    d_plat_comm = quantize_money(-(new_cum_plat_comm - prev_cum_plat_comm_rev), decimals)
    d_agent_comm = quantize_money(-(new_cum_agent_comm - prev_cum_agent_comm_rev), decimals)
    d_plat_cpn = quantize_money(new_cum_plat_cpn - prev_cum_plat_cpn_rev, decimals)
    d_agent_cpn = quantize_money(new_cum_agent_cpn - prev_cum_agent_cpn_rev, decimals)

    new_cum_delivery = quantize_money(prev_cum_delivery_rev + refund_delivery_req, decimals)
    new_total_refunded = quantize_money(prev_total_refunded + total_refund_to_customer, decimals)

    # 5. 责任分界：ORDER_ABORTED 回冲骑手与运费；商家责任退款一分不扣骑手且运费窟窿由商家承担
    if rsn == "ORDER_ABORTED":
        new_cum_aborted_deliv = quantize_money(prev_cum_aborted_delivery_rev + refund_delivery_req, decimals)
        if new_total_refunded >= orig_customer_paid and orig_customer_paid > ZERO:
            new_cum_rider_clawback = orig_rider_net
        elif orig_delivery_fee > ZERO:
            if new_cum_aborted_deliv >= orig_delivery_fee:
                new_cum_rider_clawback = orig_rider_net
            else:
                new_cum_rider_clawback = quantize_money(
                    orig_rider_net * new_cum_aborted_deliv / orig_delivery_fee, decimals
                )
        else:
            new_cum_rider_clawback = prev_cum_rider_clawback

        d_rider = quantize_money(-(new_cum_rider_clawback - prev_cum_rider_clawback), decimals)
        d_platform = quantize_money(d_plat_comm + d_plat_cpn - refund_delivery_req - d_rider, decimals)
        d_agent = quantize_money(d_agent_comm + d_agent_cpn, decimals)
        d_merchant = quantize_money(
            -total_refund_to_customer - d_tax - d_platform - d_agent - d_rider,
            decimals,
        )
    else:
        # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手不扣，退给顾客的运费由商家自担
        new_cum_aborted_deliv = prev_cum_aborted_delivery_rev
        new_cum_rider_clawback = prev_cum_rider_clawback
        d_rider = z
        d_platform = quantize_money(d_plat_comm + d_plat_cpn, decimals)
        d_agent = quantize_money(d_agent_comm + d_agent_cpn, decimals)
        d_merchant = quantize_money(
            -total_refund_to_customer - d_tax - d_platform - d_agent - d_rider,
            decimals,
        )

    # 校验五方守恒
    if d_merchant + d_platform + d_agent + d_rider + d_tax != quantize_money(-total_refund_to_customer, decimals):
        raise AssertionError("Refund five-party conservation violated")

    return RefundCalculation(
        merchant_delta=d_merchant,
        platform_delta=d_platform,
        agent_delta=d_agent,
        rider_delta=d_rider,
        tax_delta=d_tax,
        customer_cash_delta=quantize_money(-total_refund_to_customer, decimals),
        tax_breakdown_delta=tax_breakdown_delta,
        new_cum_lines_refunded=new_cum_lines,
        new_cum_goods_net_rev=new_cum_goods_net,
        new_cum_comm_base_rev=new_cum_comm_base,
        new_cum_plat_comm_rev=new_cum_plat_comm,
        new_cum_agent_comm_rev=new_cum_agent_comm,
        new_cum_plat_cpn_rev=new_cum_plat_cpn,
        new_cum_agent_cpn_rev=new_cum_agent_cpn,
        new_cum_tax_rev=new_cum_tax,
        new_cum_delivery_rev=new_cum_delivery,
        new_cum_aborted_delivery_rev=new_cum_aborted_deliv,
        new_cum_rider_clawback=new_cum_rider_clawback,
    )
