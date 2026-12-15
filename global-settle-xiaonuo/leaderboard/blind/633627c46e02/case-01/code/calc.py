# -*- coding: utf-8 -*-
"""分账计算核心（纯函数，全 Decimal）：多税率拆税、阶梯抽成、骑手收入与五方守恒。

五方守恒不变量：merchant + platform + agent + rider + tax == customer_paid（每笔分录强制成立），
商家净额作为残差项闭环，从构造上保证"差一分都不行"。
"""
from __future__ import annotations

from decimal import Decimal

from money import ZERO, parse_dec, q

GOLD_RIDER_BONUS_RATE = Decimal("0.10")


def gold_bonus_rate(rule: dict) -> Decimal:
    raw = (rule.get("ext_config") or {}).get("gold_rider_bonus_rate")
    return parse_dec(raw, "gold_rider_bonus_rate") if raw is not None else GOLD_RIDER_BONUS_RATE


def line_gross_by_category(order_lines: list[dict], decimals: int,
                           line_borne: dict[str, Decimal] | None = None) -> dict[str, Decimal]:
    """按品类汇总商品行含税小计（unit_price × qty，逐行定点）。

    line_borne：各行商家自担券折扣（冲减成交对价与税基）；平台/代理代付不冲减。
    """
    gross: dict[str, Decimal] = {}
    for line in order_lines:
        unit = parse_dec(line.get("unit_price", "0"), "unit_price")
        qty = line.get("qty", 1)
        if isinstance(qty, float) and qty == int(qty):
            qty = int(qty)
        if not isinstance(qty, int) or qty < 1:
            raise ValueError(f"line {line.get('line_id')}: qty must be a positive integer")
        if unit < 0:
            raise ValueError(f"line {line.get('line_id')}: unit_price must be >= 0")
        amount = q(unit * qty, decimals)
        if line_borne:
            amount -= q(line_borne.get(str(line.get("line_id")), ZERO), decimals)
        cat = str(line.get("category") or "DEFAULT")
        gross[cat] = gross.get(cat, ZERO) + amount
    return gross


def rate_of(rule: dict, category: str) -> Decimal:
    rates = rule["category_tax_rates"]
    if category in rates:
        return rates[category]
    return rule["default_tax_rate"]


def split_tax(gross_by_cat: dict[str, Decimal], rule: dict, tax_charged, retain: Decimal | None = None):
    """逐品类拆税。

    INCLUSIVE：税内含于价格，tax_c = gross_c × r / (1 + r)，net_c = gross_c - tax_c；
    EXCLUSIVE：价格不含税，net_c = gross_c；tax_c = gross_c × r
      （订单显式传 tax_charged 时，以该总额按品类比例分摊并做尾差归最大品类）。

    retain 为保留比例（取消餐损场景）：先对品类含税额打折再拆税，
    EXCLUSIVE 显式税额场景对拆好的品类税同步打折。
    """
    decimals = rule["currency_decimals"]
    factor = retain if retain is not None else Decimal("1")
    tax_by_cat: dict[str, Decimal] = {}
    net_by_cat: dict[str, Decimal] = {}

    if rule["tax_mode"] == "INCLUSIVE":
        for cat, gross in gross_by_cat.items():
            kept = q(gross * factor, decimals)
            rate = rate_of(rule, cat)
            tax_c = q(kept * rate / (Decimal("1") + rate), decimals)
            tax_by_cat[cat] = tax_c
            net_by_cat[cat] = kept - tax_c
        return tax_by_cat, net_by_cat

    # EXCLUSIVE
    raw_tax = {cat: q(gross * rate_of(rule, cat), decimals) for cat, gross in gross_by_cat.items()}
    if tax_charged is not None:
        charged = parse_dec(tax_charged, "tax_charged")
        total_raw = sum(raw_tax.values(), ZERO)
        alloc: dict[str, Decimal] = {}
        if total_raw == 0:
            # 无税率信息：全额挂缺省品类，保证 tax_charged 完整入账
            alloc = {c: ZERO for c in gross_by_cat}
            first = next(iter(gross_by_cat), None)
            if first is not None:
                alloc[first] = q(charged, decimals)
        else:
            running = ZERO
            for cat in gross_by_cat:
                alloc[cat] = q(charged * raw_tax[cat] / total_raw, decimals)
                running += alloc[cat]
            residue = q(charged, decimals) - running
            if residue != 0 and alloc:
                biggest = max(alloc, key=lambda c: alloc[c])
                alloc[biggest] += residue
        for cat in gross_by_cat:
            kept = q(gross_by_cat[cat] * factor, decimals)
            net_by_cat[cat] = kept
            tax_by_cat[cat] = q(alloc[cat] * factor, decimals)
        return tax_by_cat, net_by_cat

    for cat, gross in gross_by_cat.items():
        kept = q(gross * factor, decimals)
        net_by_cat[cat] = kept
        tax_by_cat[cat] = q(raw_tax[cat] * factor, decimals)
    return tax_by_cat, net_by_cat


def match_tier(tiers: list[dict], cumulative: Decimal) -> dict | None:
    """阶梯匹配 [min_gmv, max_gmv)；越过所有档位则取最高档。"""
    chosen = None
    for tier in sorted(tiers, key=lambda t: t["min_gmv"]):
        if cumulative >= tier["min_gmv"] and (tier["max_gmv"] is None or cumulative < tier["max_gmv"]):
            return tier
        if cumulative >= tier["min_gmv"]:
            chosen = tier
    return chosen


INF = Decimal("Infinity")


def progressive_commission(start_cum: Decimal, amount: Decimal, tiers: list[dict],
                           decimals: int) -> tuple[Decimal, Decimal]:
    """超额累进分段计费（个税式）：在月度累计轴 [start_cum, start_cum+amount) 上逐段套率。

    例：tiers [0,10000)@18%+4% / [10000,∞)@14%+3%，start=9000、amount=3000 时
    前 1000 按一档、后 2000 按二档；每段独立定点后求和。
    """
    plat = agent = ZERO
    lo, hi = start_cum, start_cum + amount
    for tier in sorted(tiers, key=lambda t: t["min_gmv"]):
        t_lo = tier["min_gmv"]
        t_hi = tier["max_gmv"] if tier["max_gmv"] is not None else INF
        seg_lo = max(lo, t_lo)
        seg_hi = min(hi, t_hi)
        if seg_hi > seg_lo:
            seg = seg_hi - seg_lo
            plat += q(seg * tier["platform_rate"], decimals)
            agent += q(seg * tier["agent_rate"], decimals)
    return plat, agent


def commission_base_mode(rule: dict) -> str:
    return str((rule.get("ext_config") or {}).get("commission_base_mode") or "NET_AFTER_MERCHANT_COUPON")


def rider_income(delivery: dict, rule: dict, tier: str | None, decimals: int,
                 *, base_only: bool = False) -> Decimal:
    """骑手配送收入 = 基础费 + 距离/天气/夜间加价（+ 金牌激励）。

    base_only：商家违约空跑场景，仅基础费、无加价与金牌激励。
    """
    base = parse_dec(delivery.get("rider_base_fee", "0"), "rider_base_fee")
    if base_only:
        return q(base, decimals)
    dist = parse_dec(delivery.get("distance_surcharge", "0"), "distance_surcharge")
    weather = parse_dec(delivery.get("weather_surcharge", "0"), "weather_surcharge")
    night = parse_dec(delivery.get("night_surcharge", "0"), "night_surcharge")
    total = q(base + dist + weather + night, decimals)
    if tier == "GOLD":
        total += q(base * gold_bonus_rate(rule), decimals)
    return q(total, decimals)


def _splits(customer_paid: Decimal, merchant: Decimal, platform: Decimal, agent: Decimal,
            rider: Decimal, tax: Decimal, decimals: int) -> dict[str, str]:
    return {
        "customer_paid": _f(customer_paid, decimals),
        "merchant_net": _f(merchant, decimals),
        "platform_net": _f(platform, decimals),
        "agent_net": _f(agent, decimals),
        "rider_net": _f(rider, decimals),
        "tax_amount": _f(tax, decimals),
    }


def _f(v: Decimal, decimals: int) -> str:
    from money import fmt
    return fmt(v, decimals)


def settle_complete(order: dict, rule: dict, rider_tier: str | None, prior_cum: Decimal,
                    line_borne: dict[str, Decimal] | None = None,
                    subsidy_plat: Decimal = ZERO, subsidy_agent: Decimal = ZERO) -> dict:
    """完单结算：券后有效净商品额累进抽佣 + 骑手全额收入 + 配送差额平台吸收/盈余。

    subsidy_plat / subsidy_agent：平台与代理的代客出资补贴（付给商家），
    直接冲减双方净额、等额抬高商家残差，五方和仍严格等于顾客实付。
    """
    decimals = rule["currency_decimals"]
    delivery = order.get("delivery_pricing") or {}
    lines = order.get("lines") or []
    gross_by_cat = line_gross_by_category(lines, decimals, line_borne)
    tax_by_cat, net_by_cat = split_tax(gross_by_cat, rule, order.get("tax_charged"))
    net_goods = sum(net_by_cat.values(), ZERO)
    tax_total = sum(tax_by_cat.values(), ZERO)

    # 抽成基数：默认扣商家自担券后的不含税净额；GROSS_EX_TAX 则用不扣券的不含税净额
    if commission_base_mode(rule) == "GROSS_EX_TAX" and line_borne:
        base_by_cat = line_gross_by_category(lines, decimals)
        _, base_net_by_cat = split_tax(base_by_cat, rule, order.get("tax_charged"))
        gmv_base = sum(base_net_by_cat.values(), ZERO)
    else:
        gmv_base = net_goods

    plat_com, agent_com = progressive_commission(prior_cum, gmv_base, rule["commission_tiers"], decimals)

    rider_total = rider_income(delivery, rule, rider_tier, decimals)
    fee = parse_dec(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee")
    customer_paid = parse_dec(order.get("customer_paid", "0"), "customer_paid")

    platform_net = plat_com + q(fee, decimals) - rider_total - subsidy_plat  # 配送亏损补贴 / 盈余均归平台
    agent_net = agent_com - subsidy_agent
    rider_net = rider_total
    merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_total

    return {
        "splits": _splits(customer_paid, merchant_net, platform_net, agent_net, rider_net, tax_total, decimals),
        "tax_breakdown": {c: _f(v, decimals) for c, v in tax_by_cat.items()},
        "gmv_net": gmv_base,
        "deltas": {
            "merchant": merchant_net,
            "platform": platform_net,
            "agent": agent_net,
            "rider": rider_net,
            "tax": tax_total,
        },
        "customer_cash": customer_paid,
        "com_plat": plat_com,
        "com_agent": agent_com,
        "detail": {
            "goods_gross": sum(gross_by_cat.values(), ZERO),
            "net_goods": net_goods,
            "tax": tax_total,
            "delivery_fee": q(fee, decimals),
            "rider_total": rider_total,
        },
    }


def settle_cancel(order: dict, rule: dict, rider_tier: str | None, prior_cum: Decimal,
                  stage: str, fault: str, line_borne: dict[str, Decimal] | None = None) -> dict:
    """分阶段取消结算：全额退款 / 商家空跑赔 / 顾客餐损 30%、50% 四种形态。"""
    decimals = rule["currency_decimals"]
    delivery = order.get("delivery_pricing") or {}
    zero_splits = _splits(ZERO, ZERO, ZERO, ZERO, ZERO, ZERO, decimals)

    def empty(gmv=ZERO):
        return {
            "splits": zero_splits,
            "tax_breakdown": {},
            "gmv_net": gmv,
            "deltas": {k: ZERO for k in ("merchant", "platform", "agent", "rider", "tax")},
            "customer_cash": ZERO,
            "com_plat": ZERO,
            "com_agent": ZERO,
            "retain_factor": ZERO,
            "detail": {"goods_gross": ZERO, "net_goods": ZERO, "tax": ZERO,
                       "delivery_fee": ZERO, "rider_total": ZERO},
        }

    # 平台原因或备餐前取消：全额退款，五方全零（券与预算全额回退由调用方处理）
    if fault == "PLATFORM" or stage == "BEFORE_ACCEPT":
        return empty()

    if fault == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            base = q(parse_dec(delivery.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
            splits = _splits(ZERO, -base, ZERO, ZERO, base, ZERO, decimals)
            return {
                "splits": splits,
                "tax_breakdown": {},
                "gmv_net": ZERO,
                "deltas": {"merchant": -base, "platform": ZERO, "agent": ZERO, "rider": base, "tax": ZERO},
                "customer_cash": ZERO,
                "com_plat": ZERO,
                "com_agent": ZERO,
                "retain_factor": ZERO,
                "detail": {"goods_gross": ZERO, "net_goods": ZERO, "tax": ZERO,
                           "delivery_fee": ZERO, "rider_total": base},
            }
        return empty()

    # 顾客违约餐损
    if fault == "CUSTOMER" and stage in ("PREPARING", "RIDER_PICKED_UP"):
        retain = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
        keep_delivery = stage == "RIDER_PICKED_UP"

        gross_by_cat = line_gross_by_category(order.get("lines") or [], decimals, line_borne)
        tax_by_cat, net_by_cat = split_tax(gross_by_cat, rule, order.get("tax_charged"), retain=retain)
        net_ret = sum(net_by_cat.values(), ZERO)
        tax_total = sum(tax_by_cat.values(), ZERO)
        retained_gross = q(sum(gross_by_cat.values(), ZERO) * retain, decimals)

        if commission_base_mode(rule) == "GROSS_EX_TAX" and line_borne:
            base_by_cat = line_gross_by_category(order.get("lines") or [], decimals)
            _, base_net = split_tax(base_by_cat, rule, order.get("tax_charged"), retain=retain)
            gmv_base = sum(base_net.values(), ZERO)
        else:
            gmv_base = net_ret

        plat_com, agent_com = progressive_commission(prior_cum, gmv_base, rule["commission_tiers"], decimals)

        fee = q(parse_dec(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)
        rider_total = rider_income(delivery, rule, rider_tier, decimals) if keep_delivery else ZERO
        platform_net = plat_com + (fee - rider_total if keep_delivery else ZERO)
        agent_net = agent_com
        customer_cash = retained_gross + (fee if keep_delivery else ZERO)
        merchant_net = customer_cash - platform_net - agent_net - rider_total - tax_total

        return {
            "splits": _splits(customer_cash, merchant_net, platform_net, agent_net, rider_total, tax_total, decimals),
            "tax_breakdown": {c: _f(v, decimals) for c, v in tax_by_cat.items()},
            "gmv_net": gmv_base,
            "deltas": {
                "merchant": merchant_net,
                "platform": platform_net,
                "agent": agent_net,
                "rider": rider_total,
                "tax": tax_total,
            },
            "customer_cash": customer_cash,
            "com_plat": plat_com,
            "com_agent": agent_com,
            "retain_factor": retain if keep_delivery else retain,
            "detail": {
                "goods_gross": retained_gross,
                "net_goods": net_ret,
                "tax": tax_total,
                "delivery_fee": fee if keep_delivery else ZERO,
                "rider_total": rider_total,
            },
        }

    # 未定义组合：保守全额退款
    return empty()
