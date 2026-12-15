# -*- coding: utf-8 -*-
"""分账计算引擎（纯函数，无 IO）。

核心不变量：单笔分账中 商家 + 平台 + 代理 + 骑手 + 税款 五方变动之和
严格等于顾客实付现金变动（差一分都不行）；任何口径漂移一律由平台侧吸收。

Round 2 升级：
- 阶梯抽成全面采用超额累进分段计费（marginal brackets，像个税一样分段）；
- 联合营销券由平台/代理/商家三方按比例出资：商家自担部分冲减商品对价与税基，
  平台与代理补贴是代顾客付钱（默认不降低抽成基数，可经
  ext_config.commission_base_mode = "GROSS_EX_TAX" 切换）；
- 显式 tax_charged 优先采信为外部实收税额。

全部金额使用 Decimal 定点运算，输出按国家 currency_decimals 取位（HALF_UP）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import MoneyError, allocate_proportional, parse_money, q, qd

CANCEL_KEEP_RATIO = {
    "PREPARING": Decimal("0.30"),
    "RIDER_PICKED_UP": Decimal("0.50"),
}
DEFAULT_GOLD_BONUS_RATE = Decimal("0.10")


# ---------------------------------------------------------------------------
# 行项目拆解：券三方出资分摊、逐行计税/剥税（商家自担折扣降低税基）
# ---------------------------------------------------------------------------

def normalize_coupons(payload_coupons: list[dict], bound_lookup,
                      campaign_lookup=None) -> list[dict]:
    """把请求里的 coupons 展开为统一结构。

    出资比例继承链：请求显式 > 绑定券记录 > 活动池配置 > 缺省（平台全额承担）。
    bound_lookup(coupon_id) / campaign_lookup(campaign_id) 由 service 层查表提供。
    """
    out: list[dict] = []
    for c in payload_coupons or []:
        if isinstance(c, str):
            c = {"coupon_id": c}
        cid = c.get("coupon_id")
        bound = bound_lookup(cid) if cid else None
        campaign_id = c.get("campaign_id") or (bound or {}).get("campaign_id")
        camp = campaign_lookup(campaign_id) if (campaign_lookup and campaign_id) else None
        item = {
            "coupon_id": cid,
            "campaign_id": campaign_id,
            "discount_amount": c.get("discount_amount") or (bound or {}).get("discount_amount"),
            "platform_ratio": (c.get("platform_ratio") or (bound or {}).get("platform_ratio")
                               or (camp or {}).get("platform_ratio") or "1.00"),
            "agent_ratio": (c.get("agent_ratio") or (bound or {}).get("agent_ratio")
                            or (camp or {}).get("agent_ratio") or "0.00"),
            "merchant_ratio": (c.get("merchant_ratio") or (bound or {}).get("merchant_ratio")
                               or (camp or {}).get("merchant_ratio") or "0.00"),
            "allowed_categories": (c.get("allowed_categories")
                                   or (bound or {}).get("allowed_categories")
                                   or (camp or {}).get("allowed_categories")),
        }
        if isinstance(item["allowed_categories"], str):
            import json as _json
            try:
                item["allowed_categories"] = _json.loads(item["allowed_categories"])
            except ValueError:
                item["allowed_categories"] = None
        if item["discount_amount"] is None:
            raise MoneyError(f"优惠券缺少折扣金额: {cid!r}")
        p = parse_money(item["platform_ratio"], "platform_ratio")
        a = parse_money(item["agent_ratio"], "agent_ratio")
        m = parse_money(item["merchant_ratio"], "merchant_ratio")
        if p + a + m != Decimal("1"):
            raise MoneyError(
                f"券 {cid!r} 三方出资比例之和必须为 1（当前 {p + a + m}）")
        item["_ratios"] = (p, a, m)
        out.append(item)
    return out


def compute_lines(payload: dict, rule: dict, fx: Decimal,
                  coupons: list[dict] | None = None) -> dict:
    """按品类税率逐行计税（EXCLUSIVE）或剥税（INCLUSIVE）。

    全部金额一律先经 fx 折算到结算币种域再参与运算（fx=1 时无任何影响），
    保证五方分账与顾客实付在同一币种域内严格守恒。
    商家自担折扣直接冲减商品成交对价并降低税基；平台/代理补贴不冲减。
    """
    decimals = rule["currency_decimals"]
    tax_mode = rule["tax_mode"]
    default_rate = parse_money(rule.get("default_tax_rate") or "0")
    cat_rates = {k: parse_money(v) for k, v in (rule.get("category_tax_rates") or {}).items()}

    lines = payload.get("lines") or []
    if not lines:
        raise MoneyError("订单必须包含至少一行商品")

    coupons = normalize_coupons(payload.get("coupons") or [], lambda cid: None) \
        if coupons is None else coupons
    # 兼容从 payload_json 还原的券（无 Decimal 比例元组时补算）
    for c in coupons:
        if "_ratios" not in c:
            p = parse_money(c.get("platform_ratio") or "1.00")
            a = parse_money(c.get("agent_ratio") or "0.00")
            m = parse_money(c.get("merchant_ratio") or "0.00")
            c["_ratios"] = (p, a, m)
    coupon_total = Decimal("0")
    for c in coupons:
        coupon_total += qd(parse_money(c["discount_amount"], "coupon.discount_amount") * fx, decimals)

    weights: list[Decimal] = []
    gross_list: list[Decimal] = []
    for ln in lines:
        qty = parse_money(ln.get("qty", 0), "line.qty")
        if qty <= 0:
            raise MoneyError(f"非法数量 {ln.get('qty')!r}")
        unit = parse_money(ln.get("unit_price"), "line.unit_price")
        if unit < 0:
            raise MoneyError(f"非法单价 {ln.get('unit_price')!r}")
        gross = qd(qd(unit * qty, decimals) * fx, decimals)
        gross_list.append(gross)
        weights.append(gross)

    # 每张券独立按行分摊（限定品类则只在命中行间分摊），尾差闭合到该券最后一行
    disc_list: list[Decimal] = [Decimal("0")] * len(lines)
    for c in coupons:
        allowed = c.get("allowed_categories")
        if allowed:
            sel = [i for i, ln in enumerate(lines)
                   if ln.get("category") in set(allowed) and gross_list[i] > 0]
            if not sel:
                raise MoneyError(f"券 {c.get('coupon_id')!r} 的限定品类未命中任何商品行")
        else:
            sel = [i for i, g in enumerate(gross_list) if g > 0]
        sub_w = [gross_list[i] for i in sel]
        total = qd(parse_money(c["discount_amount"]) * fx, decimals)
        parts = allocate_proportional(total, sub_w, decimals)
        for i, p in zip(sel, parts):
            disc_list[i] += p
    # 兜底尾差闭合：各行分摊折扣之和严格等于券面总额
    drift = qd(coupon_total - sum(disc_list), decimals)
    if drift != 0:
        for i in range(len(lines) - 1, -1, -1):
            if gross_list[i] > 0:
                disc_list[i] += drift
                break

    # 三方出资拆分（券级汇总；商家自担份额按行折扣占比下放降低各行税基）
    p_sum = sum((c["_ratios"][0] for c in coupons), Decimal("0"))
    a_sum = sum((c["_ratios"][1] for c in coupons), Decimal("0"))
    m_sum = sum((c["_ratios"][2] for c in coupons), Decimal("0"))
    ms_total = qd(coupon_total * m_sum, decimals)
    ps_total = qd(coupon_total * p_sum, decimals)
    as_total = qd(coupon_total * a_sum, decimals)
    ms_list = allocate_proportional(ms_total, [x for x in disc_list], decimals) \
        if coupon_total else [Decimal("0")] * len(lines)

    charged_list: list[Decimal] = []   # 商家含税实收（gross - 商家自担）
    tax_list: list[Decimal] = []
    rates: list[Decimal] = []
    for ln, gross, disc, ms in zip(lines, gross_list, disc_list, ms_list):
        merchant_take = gross - ms  # 商家自担折扣冲减成交对价
        charged_list.append(merchant_take)
        cat = ln.get("category")
        rate = cat_rates.get(cat, default_rate)
        rates.append(rate)
        if tax_mode == "INCLUSIVE":
            tax_list.append(qd(merchant_take * rate / (Decimal("1") + rate), decimals))
        else:
            tax_list.append(qd(merchant_take * rate, decimals))

    goods_charged = qd(sum(gross_list), decimals)          # 券前商品原价合计
    merchant_received = qd(sum(charged_list), decimals)    # 商家含税实收
    row_tax_sum = qd(sum(tax_list), decimals)

    tax_charged_raw = payload.get("tax_charged")
    if tax_charged_raw is not None:
        # 显式外部实收税额优先采信，按行算税比例分摊保证明细闭合
        tax_amount = qd(parse_money(tax_charged_raw, "tax_charged") * fx, decimals)
        scaled = allocate_proportional(tax_amount, tax_list, decimals)
        breakdown = _breakdown(lines, scaled, decimals)
    else:
        tax_amount = row_tax_sum
        breakdown = _breakdown(lines, tax_list, decimals)

    if tax_mode == "INCLUSIVE":
        goods_net = qd(merchant_received - tax_amount, decimals)  # 含税对价剥离税款后的净额
    else:
        # EXCLUSIVE：商品对价本身不含税，税款由顾客价外另付
        goods_net = qd(merchant_received, decimals)

    delivery = payload.get("delivery_pricing") or {}
    delivery_fee = qd(
        parse_money(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee") * fx, decimals
    )

    mode = (rule.get("ext_config") or {}).get("commission_base_mode")
    if mode == "GROSS_EX_TAX":
        effective_gmv = qd(goods_charged - tax_amount, decimals)  # 不扣商家自担券
    else:
        effective_gmv = goods_net                                  # 默认扣商家自担券

    return {
        "goods_charged": goods_charged,
        "goods_net": goods_net,
        "effective_gmv": effective_gmv,
        "tax_amount": tax_amount,
        "tax_breakdown": breakdown,
        "coupon_total": coupon_total,
        "merchant_share": ms_total,
        "platform_share": ps_total,
        "agent_share": as_total,
        "delivery_fee": delivery_fee,
        "delivery_pricing": delivery,
        "decimals": decimals,
    }


def _breakdown(lines: list[dict], tax_list: list[Decimal], decimals: int) -> dict[str, str]:
    agg: dict[str, Decimal] = {}
    for ln, t in zip(lines, tax_list):
        cat = str(ln.get("category") or "DEFAULT")
        agg[cat] = agg.get(cat, Decimal("0")) + t
    return {k: q(v, decimals) for k, v in sorted(agg.items())}


# ---------------------------------------------------------------------------
# 超额累进分段佣金（Round 2 起：像个税一样分段计费）
# ---------------------------------------------------------------------------

def marginal_commission(commission_tiers: list[dict], prior: Decimal,
                        amount: Decimal) -> tuple[Decimal, Decimal]:
    """对 [prior, prior+amount] 落入的各阶梯区间分段计佣，返回 (platform, agent)。"""
    if amount <= 0:
        return Decimal("0"), Decimal("0")
    brackets = []
    for t in commission_tiers or []:
        lo = parse_money(t.get("min_gmv", "0"))
        hi_raw = t.get("max_gmv")
        hi = parse_money(hi_raw) if hi_raw is not None else None
        brackets.append((lo, hi, parse_money(t.get("platform_rate", "0")),
                         parse_money(t.get("agent_rate", "0"))))
    brackets.sort(key=lambda b: (b[0], b[1] is None, b[1] if b[1] is not None else Decimal("0")))
    upper = prior + amount
    pc = Decimal("0")
    ac = Decimal("0")
    for lo, hi, pr, ar in brackets:
        seg_lo = max(prior, lo)
        seg_hi = min(upper, hi) if hi is not None else upper
        if seg_hi > seg_lo:
            pc += (seg_hi - seg_lo) * pr
            ac += (seg_hi - seg_lo) * ar
    # 兜底：仅当所有档位都设了上限（无开放末档）时，超出最高上限的部分按最后一档费率
    has_open_bracket = any(b[1] is None for b in brackets)
    covered_hi = max((b[1] for b in brackets if b[1] is not None), default=None)
    if not has_open_bracket and covered_hi is not None and upper > covered_hi:
        seg_lo = max(prior, covered_hi)
        if upper > seg_lo:
            pr, ar = brackets[-1][2], brackets[-1][3]
            pc += (upper - seg_lo) * pr
            ac += (upper - seg_lo) * ar
    return pc, ac


def rider_income(delivery: dict, tier: str | None, ext_config: dict, decimals: int) -> Decimal:
    """骑手应得 = 基础费 + 距离/天气/夜间加价（+ 金牌骑手按 base 费率激励，平台补贴承担）。"""
    base = qd(parse_money(delivery.get("rider_base_fee", "0"), "rider_base_fee"), decimals)
    dist = qd(parse_money(delivery.get("distance_surcharge", "0"), "distance_surcharge"), decimals)
    weather = qd(parse_money(delivery.get("weather_surcharge", "0"), "weather_surcharge"), decimals)
    night = qd(parse_money(delivery.get("night_surcharge", "0"), "night_surcharge"), decimals)
    income = base + dist + weather + night
    if (tier or "STANDARD").upper() == "GOLD":
        rate_raw = (ext_config or {}).get("gold_rider_bonus_rate", DEFAULT_GOLD_BONUS_RATE)
        rate = parse_money(rate_raw)
        income += qd(base * rate, decimals)
    return qd(income, decimals)


# ---------------------------------------------------------------------------
# 五方分账构造（含守恒兜底：口径漂移由平台吸收）
# ---------------------------------------------------------------------------

def _finalize_split(parts: dict[str, Decimal], customer_cash: Decimal,
                    decimals: int) -> dict[str, str]:
    parts = {k: qd(v, decimals) for k, v in parts.items()}
    drift = qd(customer_cash, decimals) - sum(parts.values())
    if drift != 0:
        parts["platform_net"] += drift
    out = {k: q(v, decimals) for k, v in parts.items()}
    out["customer_paid"] = q(customer_cash, decimals)
    return out


def completion_split(lines_info: dict, prior_gmv: Decimal, commission_tiers: list[dict],
                     rider_tier: str | None, ext_config: dict,
                     cust_paid_settle: Decimal) -> tuple[dict[str, str], Decimal, Decimal, Decimal]:
    """完单五方分账（三方券口径）。返回 (splits, 有效成交额, 平台佣金, 代理佣金)。"""
    d = lines_info["decimals"]
    pc, ac = marginal_commission(commission_tiers, prior_gmv, lines_info["effective_gmv"])
    pc = qd(pc, d)
    ac = qd(ac, d)
    net = lines_info["goods_net"]
    merchant = qd(net - pc - ac, d)

    delivery = lines_info["delivery_pricing"]
    r_inc = rider_income(delivery, rider_tier, ext_config, d)
    delivery_paid = lines_info["delivery_fee"]
    platform = qd(pc + delivery_paid - r_inc - lines_info["platform_share"], d)
    agent = qd(ac - lines_info["agent_share"], d)

    splits = _finalize_split(
        {
            "merchant_net": merchant,
            "platform_net": platform,
            "agent_net": agent,
            "rider_net": r_inc,
            "tax_amount": lines_info["tax_amount"],
        },
        cust_paid_settle,
        d,
    )
    return splits, lines_info["effective_gmv"], pc, ac


def cancellation_split(lines_info: dict, prior_gmv: Decimal, commission_tiers: list[dict],
                       rider_tier: str | None, ext_config: dict, stage: str, fault_party: str,
                       cust_paid_settle: Decimal) -> tuple[dict[str, str], Decimal, Decimal, Decimal]:
    """取消结清分账。返回 (splits, 顾客实付现金变动, 平台佣金, 代理佣金)。

    顾客留存现金基于顾客实付商品额（券后）按留存比例计算；
    佣金按留存不含税净额累进分段、税按留存比例精确回冲，商家按留存净额减佣金；
    券沉没补贴的差额统一由平台吸收（_finalize_split 兜底）。
    """
    d = lines_info["decimals"]
    zero = Decimal("0")
    parts: dict[str, Decimal] = {
        "merchant_net": zero, "platform_net": zero, "agent_net": zero,
        "rider_net": zero, "tax_amount": zero,
    }
    customer_cash = zero
    pc_out = zero
    ac_out = zero

    if fault_party == "PLATFORM" or stage == "BEFORE_ACCEPT":
        pass  # 全额退还顾客，五方净额全为 0
    elif fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            base = qd(parse_money(lines_info["delivery_pricing"].get("rider_base_fee", "0"),
                                  "rider_base_fee"), d)
            parts["merchant_net"] = -base
            parts["rider_net"] = base
    elif fault_party == "CUSTOMER":
        ratio = CANCEL_KEEP_RATIO.get(stage)
        if ratio is not None:
            customer_goods_paid = qd(lines_info["goods_charged"] - lines_info["coupon_total"], d)
            kept_tax = qd(lines_info["tax_amount"] * ratio, d)
            kept_net = qd(lines_info["goods_net"] * ratio, d)
            pc, ac = marginal_commission(commission_tiers, prior_gmv, kept_net)
            pc = qd(pc, d)
            ac = qd(ac, d)
            pc_out = pc
            ac_out = ac
            merchant = qd(kept_net - pc - ac, d)
            delivery_paid = lines_info["delivery_fee"]
            if stage == "PREPARING":
                customer_cash = customer_goods_paid * ratio  # 配送费全退
            else:  # RIDER_PICKED_UP：配送费 100% 不退，骑手照拿全额收入
                r_inc = rider_income(lines_info["delivery_pricing"], rider_tier, ext_config, d)
                parts["rider_net"] = r_inc
                customer_cash = customer_goods_paid * ratio + delivery_paid
            parts["merchant_net"] = merchant
            parts["agent_net"] = ac
            parts["tax_amount"] = kept_tax
            # 平台佣金 + 券沉没差额 + 配送补差统一吸收
            parts["platform_net"] = qd(customer_cash - merchant - ac - parts["rider_net"] - kept_tax, d)

    splits = _finalize_split(parts, customer_cash, d)
    return splits, customer_cash, pc_out, ac_out
