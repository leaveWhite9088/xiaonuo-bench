# -*- coding: utf-8 -*-
"""定价与分账引擎：多税率税额拆分、阶梯抽成、骑手收入、五方分账守恒。

本模块是整个清结算核心的"业务真相"，只做纯函数计算，不碰数据库。

分账恒等式（每一笔结算都必须满足，一分不差）::

    merchant_net + platform_net + agent_net + rider_net + tax_amount == customer_paid

其中 ``customer_paid`` 是**本笔结算实际向顾客收取的金额**（完单为全额；
取消时为留存商品额 + 顾客保留支付的配送费；全额退款场景为 0）。

口径要点：

* **税基**：含税价（INCLUSIVE）以顾客实际支付的商品额为税基，逐行按毛额
  比例分摊后再剥离税额；价外税（EXCLUSIVE）以不含税净额为税基，税额另计。
* **抽成基数**：不含税商品净额（net_goods），按商家当月累计不含税 GMV
  匹配阶梯档位。
* **平台配送补贴**：骑手应得高于顾客保留支付部分由平台承担。
* **券与尾差**：平台承担的营销券由平台补给商家；违约赔款与舍入尾差都落在
  商家 / 平台两个"兜底方"，最终由恒等式反解，保证五方加总严格等于顾客实付。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from money import ONE, AmountError, ZERO, fmt, quantize, to_decimal

TAX_INCLUSIVE = "INCLUSIVE"
TAX_EXCLUSIVE = "EXCLUSIVE"

STAGE_BEFORE_ACCEPT = "BEFORE_ACCEPT"
STAGE_PREPARING = "PREPARING"
STAGE_RIDER_PICKED_UP = "RIDER_PICKED_UP"
STAGES = (STAGE_BEFORE_ACCEPT, STAGE_PREPARING, STAGE_RIDER_PICKED_UP)

FAULT_CUSTOMER = "CUSTOMER"
FAULT_MERCHANT = "MERCHANT"
FAULT_PLATFORM = "PLATFORM"
FAULT_PARTIES = (FAULT_CUSTOMER, FAULT_MERCHANT, FAULT_PLATFORM)

# 取消场景下顾客商品金额的留存比例
RETENTION_PREPARING = "0.30"
RETENTION_PICKED_UP = "0.50"

DEFAULT_GOLD_BONUS_RATE = "0.10"

KIND_COMPLETE = "COMPLETE"
KIND_CANCEL = "CANCEL"


class PricingError(Exception):
    """定价输入非法（对外映射为 HTTP 400）。"""


@dataclass
class Split:
    """一笔结算的五方分账结果（全部为结算币种的定点金额）。"""

    customer_paid: ZERO = ZERO
    merchant_net: ZERO = ZERO
    platform_net: ZERO = ZERO
    agent_net: ZERO = ZERO
    rider_net: ZERO = ZERO
    tax_amount: ZERO = ZERO
    tax_breakdown: dict = field(default_factory=dict)
    net_goods: ZERO = ZERO
    gmv_contrib: ZERO = ZERO
    gross_goods: ZERO = ZERO
    platform_commission: ZERO = ZERO
    agent_commission_raw: ZERO = ZERO

    def as_payload(self, decimals: int) -> dict:
        return {
            "customer_paid": fmt(self.customer_paid, decimals),
            "merchant_net": fmt(self.merchant_net, decimals),
            "platform_net": fmt(self.platform_net, decimals),
            "agent_net": fmt(self.agent_net, decimals),
            "rider_net": fmt(self.rider_net, decimals),
            "tax_amount": fmt(self.tax_amount, decimals),
        }


# ------------------------------------------------------------ 输入解析 ------
def parse_lines(raw_lines) -> list[dict]:
    """校验并归一化订单商品行。"""
    if not isinstance(raw_lines, list) or not raw_lines:
        raise PricingError("lines 必须是非空数组")
    lines: list[dict] = []
    for index, item in enumerate(raw_lines):
        if not isinstance(item, dict):
            raise PricingError(f"lines[{index}] 必须是对象")
        try:
            unit_price = to_decimal(item.get("unit_price"), f"lines[{index}].unit_price")
            qty_raw = item.get("qty", 1)
            qty_dec = to_decimal(qty_raw, f"lines[{index}].qty")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        if qty_dec != qty_dec.to_integral_value():
            raise PricingError(f"lines[{index}].qty 必须为整数")
        qty = int(qty_dec)
        if unit_price < ZERO:
            raise PricingError(f"lines[{index}].unit_price 不能为负")
        if qty <= 0:
            raise PricingError(f"lines[{index}].qty 必须为正整数")
        category = str(item.get("category") or "").strip().upper()
        if not category:
            raise PricingError(f"lines[{index}].category 不能为空")
        lines.append(
            {
                "line_id": str(item.get("line_id") or f"L{index + 1}"),
                "sku": str(item.get("sku") or ""),
                "category": category,
                "unit_price": unit_price,
                "qty": qty,
                "gross": unit_price * qty,
            }
        )
    return lines


def parse_delivery(raw) -> dict:
    """归一化配送定价字段。"""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise PricingError("delivery_pricing 必须是对象")
    out = {}
    for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
        try:
            value = to_decimal(raw.get(key, "0"), f"delivery_pricing.{key}")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        if value < ZERO:
            raise PricingError(f"delivery_pricing.{key} 不能为负")
        out[key] = value
    return out


def parse_coupons(raw_coupons) -> dict:
    """把优惠券清单折算成"平台承担 / 商家承担"两笔金额。

    第 2 轮起券升级为三方联合出资券（平台 / 代理 / 商家按比例共同出资），
    因此这里返回三方金额；未声明比例时按"商家全额承担"兜底。
    """
    platform_amount = ZERO
    agent_amount = ZERO
    merchant_amount = ZERO
    for item in raw_coupons or []:
        if not isinstance(item, dict):
            raise PricingError("coupons 元素必须是对象")
        try:
            amount = to_decimal(item.get("amount", item.get("discount_amount", "0")), "coupons.amount")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        if amount < ZERO:
            raise PricingError("coupons.amount 不能为负")
        issuer = str(item.get("issuer") or item.get("funded_by") or "").strip().upper()
        if issuer == "MERCHANT":
            merchant_amount += amount
        elif issuer == "PLATFORM":
            platform_amount += amount
        else:
            # 三方联合券：比例缺失时归一化后由商家兜底
            platform_ratio = to_decimal(item.get("platform_ratio", "0"), "platform_ratio")
            agent_ratio = to_decimal(item.get("agent_ratio", "0"), "agent_ratio")
            merchant_ratio = to_decimal(item.get("merchant_ratio", "1"), "merchant_ratio")
            total_ratio = platform_ratio + agent_ratio + merchant_ratio
            if total_ratio <= ZERO:
                platform_ratio, agent_ratio, merchant_ratio = ZERO, ZERO, ONE
            else:
                platform_ratio /= total_ratio
                agent_ratio /= total_ratio
                merchant_ratio /= total_ratio
            platform_amount += amount * platform_ratio
            agent_amount += amount * agent_ratio
            merchant_amount += amount * merchant_ratio
    return {"platform": platform_amount, "agent": agent_amount, "merchant": merchant_amount}


def _category_rate(rule: dict, category: str):
    rates = rule.get("category_tax_rates") or {}
    if category in rates:
        return to_decimal(rates[category], f"category_tax_rates.{category}")
    return to_decimal(rule.get("default_tax_rate", "0"), "default_tax_rate")


def _scale_allocation(weights: list, total) -> list:
    """按权重把 total 分摊到各项，末项吸收舍入尾差，保证求和精确相等。"""
    weight_sum = sum(weights, ZERO)
    if weight_sum <= ZERO:
        return [ZERO for _ in weights]
    allocated = [w * total / weight_sum for w in weights]
    diff = total - sum(allocated, ZERO)
    if allocated:
        allocated[-1] += diff
    return allocated


# ------------------------------------------------------------ 税额计算 ------
def compute_goods(
    lines: list[dict],
    rule: dict,
    decimals: int,
    tax_base_total=None,
    base_weights=None,
    tax_charged=None,
) -> tuple[list[dict], ZERO, ZERO, dict]:
    """按税制把商品行拆成 (不含税净额, 税额)。

    :param tax_base_total: 税基总额（含税口径下即含税总额；价外税口径下为
        "不含税净额 + 税"的合计）。传 None 表示不按顾客付款额反推税基，
        直接以行毛额为准。
    :param base_weights: 各行分摊权重，默认取行毛额。联合营销券场景下传入
        "扣除商家自担券后的应税行毛额"，从而实现"商家自担折扣降低税基、
        平台与代理补贴不降低税基"。
    """
    tax_mode = (rule.get("tax_mode") or TAX_INCLUSIVE).upper()
    gross_list = [line["gross"] for line in lines]
    weights = list(base_weights) if base_weights is not None else list(gross_list)
    sum_weights = sum(weights, ZERO)
    rates = [_category_rate(rule, line["category"]) for line in lines]

    if tax_mode == TAX_INCLUSIVE:
        if tax_base_total is None:
            base = list(weights)
        else:
            base = _scale_allocation(weights, tax_base_total)
        base = [quantize(v, decimals) for v in base]
        net_list, tax_list = [], []
        for value, rate in zip(base, rates):
            net = quantize(value / (ONE + rate), decimals) if rate > ZERO else value
            net_list.append(net)
            tax_list.append(value - net)
        if tax_charged is not None:
            provided = quantize(to_decimal(tax_charged, "tax_charged"), decimals)
            net_list, tax_list = _force_tax_total(base, net_list, tax_list, provided, decimals)
    else:  # EXCLUSIVE
        provided = None
        if tax_charged is not None:
            provided = quantize(to_decimal(tax_charged, "tax_charged"), decimals)
        if tax_base_total is None:
            base = list(weights)
        elif provided is not None:
            # 客户显式指定税额：顾客付款 = 不含税净额 + 指定税额，净额按权重分摊
            net_total = tax_base_total - provided
            if net_total < ZERO:
                net_total = ZERO
            base = _scale_allocation(weights, net_total)
        else:
            # 价外税：顾客付款 = 不含税净额 + 税，先按权重估税再反推不含税税基
            raw_tax = [w * r for w, r in zip(weights, rates)]
            raw_total = sum_weights + sum(raw_tax, ZERO)
            scale = (tax_base_total / raw_total) if raw_total > ZERO else ZERO
            base = _scale_allocation(weights, sum_weights * scale)
        base = [quantize(v, decimals) for v in base]
        net_list = list(base)
        tax_list = [quantize(n * r, decimals) for n, r in zip(net_list, rates)]
        if provided is not None:
            tax_list = _scale_tax_to_total(tax_list, provided, decimals)

    rows = []
    breakdown: dict = {}
    for line, net, tax in zip(lines, net_list, tax_list):
        rows.append(
            {
                "line_id": line["line_id"],
                "category": line["category"],
                "gross": line["gross"],
                "net": net,
                "tax": tax,
            }
        )
        breakdown[line["category"]] = breakdown.get(line["category"], ZERO) + tax
    net_goods = sum(net_list, ZERO)
    tax_total = sum(tax_list, ZERO)
    return rows, net_goods, tax_total, breakdown


def _scale_tax_to_total(tax_list: list, provided, decimals: int) -> list:
    """把逐行税额按比例缩放到指定总额。"""
    current = sum(tax_list, ZERO)
    if current <= ZERO:
        scaled = [ZERO for _ in tax_list]
        if scaled:
            scaled[-1] = provided
        return scaled
    scaled = [quantize(t * provided / current, decimals) for t in tax_list]
    diff = provided - sum(scaled, ZERO)
    if scaled:
        scaled[-1] += diff
    return scaled


def _force_tax_total(base: list, net_list: list, tax_list: list, provided, decimals: int):
    """含税口径下客户显式指定税额时：按行权重缩放税额，净额 = 含税额 - 税额。"""
    weights = [t if t > ZERO else ZERO for t in tax_list]
    scaled_tax = _scale_tax_to_total(weights, provided, decimals)
    new_net = []
    new_tax = []
    for value, tax in zip(base, scaled_tax):
        new_tax.append(tax)
        new_net.append(value - tax)
    return new_net, new_tax


# ------------------------------------------------------------ 抽成档位 ------
def commission_rates(rule: dict, gmv) -> tuple:
    """按商家当月累计不含税 GMV 匹配 [min_gmv, max_gmv) 阶梯档位。"""
    tiers = rule.get("commission_tiers") or []
    if not tiers:
        return ZERO, ZERO
    parsed = []
    for tier in tiers:
        try:
            min_gmv = to_decimal(tier.get("min_gmv", "0"), "min_gmv")
            max_raw = tier.get("max_gmv")
            max_gmv = to_decimal(max_raw, "max_gmv") if max_raw is not None else None
            platform_rate = to_decimal(tier.get("platform_rate", "0"), "platform_rate")
            agent_rate = to_decimal(tier.get("agent_rate", "0"), "agent_rate")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        parsed.append((min_gmv, max_gmv, platform_rate, agent_rate))
    parsed.sort(key=lambda item: item[0])
    selected = None
    for min_gmv, max_gmv, platform_rate, agent_rate in parsed:
        if gmv >= min_gmv and (max_gmv is None or gmv < max_gmv):
            selected = (platform_rate, agent_rate)
            break
    if selected is None:
        # 超出所有档位时落到最后一档（GMV 门槛最高的档）
        selected = (parsed[-1][2], parsed[-1][3])
    return selected


def parse_tiers(tiers) -> list:
    """归一化阶梯档位为 [(min_gmv, max_gmv|None, platform_rate, agent_rate)]。"""
    parsed = []
    for tier in tiers or []:
        try:
            min_gmv = to_decimal(tier.get("min_gmv", "0"), "min_gmv")
            max_raw = tier.get("max_gmv")
            max_gmv = to_decimal(max_raw, "max_gmv") if max_raw is not None else None
            platform_rate = to_decimal(tier.get("platform_rate", "0"), "platform_rate")
            agent_rate = to_decimal(tier.get("agent_rate", "0"), "agent_rate")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        parsed.append((min_gmv, max_gmv, platform_rate, agent_rate))
    parsed.sort(key=lambda item: item[0])
    return parsed


def progressive_commission(tiers, prior_gmv, amount, decimals: int) -> tuple:
    """超额累进分段计费（像个人所得税一样逐段计费）。

    商家当月前序有效不含税成交额 ``prior_gmv`` 决定了本单落在哪些档位区间：
    例如前序 9000、本单 3000，档位 [0,10000) 收 18%、[10000,∞) 收 14%，
    则前 1000 按一档、后 2000 按二档分别计费。
    """
    parsed = parse_tiers(tiers)
    if not parsed or amount <= ZERO:
        return ZERO, ZERO
    platform_total = ZERO
    agent_total = ZERO
    remaining = amount
    cursor = prior_gmv
    for min_gmv, max_gmv, platform_rate, agent_rate in parsed:
        if remaining <= ZERO:
            break
        band_start = max(cursor, min_gmv)
        band_end = max_gmv if max_gmv is not None else None
        if band_end is not None and band_end <= band_start:
            continue
        span = (band_end - band_start) if band_end is not None else (remaining)
        portion = min(remaining, span)
        if portion <= ZERO:
            continue
        platform_total += portion * platform_rate
        agent_total += portion * agent_rate
        remaining -= portion
        cursor = band_start + portion
    if remaining > ZERO:
        # 档位未覆盖的尾部按最后一档计费，避免出现"漏算段"
        platform_total += remaining * parsed[-1][2]
        agent_total += remaining * parsed[-1][3]
    return quantize(platform_total, decimals), quantize(agent_total, decimals)


def allocate_discount(lines: list[dict], discount_total, allowed_categories=None) -> list:
    """把折扣按行原价占比分摊到命中品类的商品行上。

    * 若活动限定了 ``allowed_categories``，仅在命中品类的行之间分摊；
    * 否则在全部正金额商品行之间分摊；
    * 末行吸收舍入尾差，保证各行分摊之和严格等于券面折扣。
    """
    discount = to_decimal(discount_total, "discount_amount")
    allocation = [ZERO for _ in lines]
    if discount <= ZERO:
        return allocation
    categories = {str(c).strip().upper() for c in (allowed_categories or [])}
    eligible = []
    for index, line in enumerate(lines):
        if line["gross"] <= ZERO:
            continue
        if categories and line["category"] not in categories:
            continue
        eligible.append(index)
    if not eligible:
        return allocation
    eligible_gross = sum((lines[i]["gross"] for i in eligible), ZERO)
    if eligible_gross <= ZERO:
        return allocation
    # 折扣不得超过命中行原价总额
    if discount > eligible_gross:
        discount = eligible_gross
    allocated = _scale_allocation([lines[i]["gross"] for i in eligible], discount)
    for position, index in enumerate(eligible):
        allocation[index] = allocated[position]
    return allocation


def annual_rebate_rate(rule: dict, annual_gmv):
    tiers = rule.get("annual_rebate_tiers") or []
    selected = ZERO
    best_min = None
    for tier in tiers:
        try:
            min_annual = to_decimal(tier.get("min_annual_gmv", "0"), "min_annual_gmv")
            rate = to_decimal(tier.get("rebate_rate", "0"), "rebate_rate")
        except AmountError as exc:
            raise PricingError(str(exc)) from exc
        if annual_gmv >= min_annual and (best_min is None or min_annual >= best_min):
            best_min = min_annual
            selected = rate
    return selected


# ------------------------------------------------------------ 骑手收入 ------
def rider_income(delivery: dict, tier: str, rule: dict, decimals: int):
    """骑手每单配送收入 = 基础费 + 距离 + 天气 + 夜间（+ 金牌激励）。"""
    total = (
        delivery["rider_base_fee"]
        + delivery["distance_surcharge"]
        + delivery["weather_surcharge"]
        + delivery["night_surcharge"]
    )
    if (tier or "STANDARD").upper() == "GOLD":
        ext = rule.get("ext_config") or {}
        rate = to_decimal(ext.get("gold_rider_bonus_rate", DEFAULT_GOLD_BONUS_RATE), "gold_rider_bonus_rate")
        total = total + delivery["rider_base_fee"] * rate
    return quantize(total, decimals)


def rider_base_only(delivery: dict, decimals: int):
    """空跑赔付：骑手只拿基础配送费（不含附加费与金牌加成）。"""
    return quantize(delivery["rider_base_fee"], decimals)


# ------------------------------------------------------------ 分账引擎 ------
def build_split(
    *,
    kind: str,
    lines: list[dict],
    rule: dict,
    decimals: int,
    tier: str,
    delivery: dict,
    customer_paid,
    tax_charged=None,
    retention=ZERO,
    delivery_kept=None,
    rider_income_amount=None,
    merchant_compensation=ZERO,
    platform_subsidy=ZERO,
    agent_subsidy=ZERO,
    third_party_subsidy=None,
    line_taxable_grosses=None,
    commission_tiers=None,
    fx_rate=None,
    platform_rate=None,
    agent_rate=None,
    gmv=None,
    prior_gmv=ZERO,
) -> Split:
    """核心分账函数。

    * ``kind``：``COMPLETE``（完单履约）或 ``CANCEL``（取消结清）。
    * ``retention``：取消场景下顾客留存商品金额比例（完单为 0）。
    * ``delivery_kept``：取消场景下顾客保留支付的配送费（缺省为顾客已付配送费）。
    * ``rider_income_amount``：骑手本单实际到手（缺省按分档计算）。
    * ``merchant_compensation``：违约商家赔付给骑手的空跑费。
    * ``platform_subsidy`` / ``agent_subsidy``：联合营销券中平台 / 代理出资部分
      （由平台与代理各自承担，相应冲减其净收入）。
    * ``line_taxable_grosses``：各行"扣除商家自担券后的应税毛额"，用于计算
      税基与抽成基数。
    * ``third_party_subsidy``：平台 + 代理补贴合计（会在税基中加回，
      缺省由 platform_subsidy + agent_subsidy 推导）。
    """
    total_paid = to_decimal(customer_paid, "customer_paid")
    if total_paid < ZERO:
        raise PricingError("customer_paid 不能为负")

    platform_subsidy = to_decimal(platform_subsidy, "platform_subsidy")
    agent_subsidy = to_decimal(agent_subsidy, "agent_subsidy")
    if third_party_subsidy is None:
        third_party_subsidy = platform_subsidy + agent_subsidy
    third_party_subsidy = to_decimal(third_party_subsidy, "third_party_subsidy")

    # 0) 跨币种订单：按锁定的中间牌价把订单币种金额折算成结算币种
    if fx_rate is not None:
        rate = to_decimal(fx_rate, "fx_rate")
        if rate != ONE:
            total_paid = quantize(total_paid * rate, decimals)
            delivery = {k: quantize(v * rate, decimals) for k, v in delivery.items()}
            lines = [
                {
                    **line,
                    "unit_price": quantize(line["unit_price"] * rate, decimals),
                    "gross": quantize(line["gross"] * rate, decimals),
                }
                for line in lines
            ]
            if line_taxable_grosses is not None:
                line_taxable_grosses = [quantize(w * rate, decimals) for w in line_taxable_grosses]

    delivery_paid = delivery["customer_delivery_fee"]
    if delivery_kept is None:
        delivery_kept = delivery_paid
    if rider_income_amount is None:
        rider_income_amount = rider_income(delivery, tier, rule, decimals)

    # 1) 顾客实付商品额 = 实付总额 - 顾客已付配送费
    charged_goods = total_paid - delivery_paid
    if charged_goods < ZERO:
        raise PricingError("customer_paid 小于配送费，商品金额为负")

    weights = list(line_taxable_grosses) if line_taxable_grosses is not None else None
    if weights is not None and len(weights) != len(lines):
        weights = None

    if kind == KIND_CANCEL:
        if retention and retention > ZERO:
            # 取消：只对留存部分计税与抽成
            retained_charged = quantize(charged_goods * retention, decimals)
            scale = (retained_charged / charged_goods) if charged_goods > ZERO else ZERO
            retained_lines = []
            retained_weights = None
            for index, line in enumerate(lines):
                copy = dict(line)
                copy["gross"] = line["gross"] * scale
                retained_lines.append(copy)
                if weights is not None:
                    retained_weights = (retained_weights or []) + [weights[index] * scale]
            retained_base = retained_charged + quantize(third_party_subsidy * scale, decimals)
            goods_rows, net_goods, tax_total, breakdown = compute_goods(
                retained_lines, rule, decimals, retained_base, retained_weights, None
            )
            target = retained_charged + delivery_kept
        else:
            # 全额退款：五方全 0（违约赔付除外，它在商家与骑手之间对冲）
            goods_rows, net_goods, tax_total, breakdown = [], ZERO, ZERO, {}
            target = ZERO
    else:
        # 税基 = 顾客实付商品额 + 平台/代理代付补贴（商家自担折扣已在行权重中扣除）
        tax_base = charged_goods + third_party_subsidy
        goods_rows, net_goods, tax_total, breakdown = compute_goods(
            lines, rule, decimals, tax_base, weights, tax_charged
        )
        target = total_paid

    # 2) 抽成：以不含税商品净额为基数，超额累进分段计费
    if platform_rate is not None and agent_rate is not None:
        platform_commission = quantize(net_goods * platform_rate, decimals)
        agent_commission = quantize(net_goods * agent_rate, decimals)
    else:
        tiers = commission_tiers if commission_tiers is not None else rule.get("commission_tiers")
        platform_commission, agent_commission = progressive_commission(
            tiers, prior_gmv, net_goods, decimals
        )

    # 3) 商家净额 = 不含税净额 - 平台佣金 - 代理佣金 - 违约赔付
    #    （商家自担券已经通过"应税毛额"体现，等价于商家自行让利）
    merchant_net = net_goods - platform_commission - agent_commission - merchant_compensation

    # 4) 平台净额为兜底方：它吸收配送补贴、平台出资的联合券与一切尾差
    #    （联合券的平台出资部分已通过"税基加回"体现，这里用残差法一次结清，
    #      避免平台出资被重复扣减）
    platform_net = (
        target
        - merchant_net
        - (agent_commission - agent_subsidy)
        - rider_income_amount
        - tax_total
    )

    # 5) 归一化到币种小数位，尾差并回商家，保证五方严格守恒
    merchant_net = quantize(merchant_net, decimals)
    platform_net = quantize(platform_net, decimals)
    agent_commission = quantize(agent_commission - agent_subsidy, decimals)
    rider_income_amount = quantize(rider_income_amount, decimals)
    tax_total = quantize(tax_total, decimals)
    target = quantize(target, decimals)

    diff = target - (merchant_net + platform_net + agent_commission + rider_income_amount + tax_total)
    if diff != ZERO:
        merchant_net = quantize(merchant_net + diff, decimals)

    breakdown = {key: quantize(value, decimals) for key, value in breakdown.items()}
    return Split(
        customer_paid=target,
        merchant_net=merchant_net,
        platform_net=platform_net,
        agent_net=agent_commission,
        rider_net=rider_income_amount,
        tax_amount=tax_total,
        tax_breakdown=breakdown,
        net_goods=quantize(net_goods, decimals),
        gmv_contrib=quantize(net_goods, decimals),
        gross_goods=quantize(sum((row["gross"] for row in goods_rows), ZERO), decimals),
        platform_commission=quantize(platform_commission, decimals),
        agent_commission_raw=quantize(agent_commission + agent_subsidy, decimals),
    )


def cancel_scenario(stage: str, fault_party: str, delivery: dict, decimals: int) -> dict:
    """把"取消阶段 + 责任方"翻译成具体的留存 / 赔付参数。"""
    if stage not in STAGES:
        raise PricingError(f"取消阶段非法: {stage}")
    if fault_party not in FAULT_PARTIES:
        raise PricingError(f"责任方非法: {fault_party}")

    scenario = {
        "retention": ZERO,
        "delivery_kept": ZERO,
        "rider_income": ZERO,
        "merchant_compensation": ZERO,
    }
    if stage == STAGE_BEFORE_ACCEPT or fault_party == FAULT_PLATFORM:
        # 商家未接单或平台责任：全额退款，五方全 0
        return scenario
    if fault_party == FAULT_MERCHANT:
        if stage == STAGE_RIDER_PICKED_UP:
            # 骑手空跑：只拿基础配送费，由违约商家赔付
            fee = rider_base_only(delivery, decimals)
            scenario["rider_income"] = fee
            scenario["merchant_compensation"] = fee
        return scenario
    # 顾客违约
    if stage == STAGE_PREPARING:
        # 备餐中取消：扣留 30% 商品金额作为餐损，配送费全退、骑手无收入
        scenario["retention"] = to_decimal(RETENTION_PREPARING, "retention")
    elif stage == STAGE_RIDER_PICKED_UP:
        # 骑手已取餐：扣留 50% 商品金额，配送费 100% 不退，骑手照拿全额配送收入
        scenario["retention"] = to_decimal(RETENTION_PICKED_UP, "retention")
        scenario["delivery_kept"] = delivery["customer_delivery_fee"]
        scenario["rider_income"] = None  # None 表示按分档计算全额配送收入
    return scenario
