# -*- coding: utf-8 -*-
"""联合券的出资拆分与多税率行分摊（纯计算）。

- 一张券的折扣 D 由平台、代理、商家按比例共担：D_m / D_p / D_a（商家、平台部分各自四舍五入，代理兜尾差）。
- 折扣只在命中的商品行之间按行原价占比分摊；每一方的份额在行上再做一次闭合分摊，
  保证「各行之和 == 券面该方份额」且「每行 商家+平台+代理 == 该行分摊到的折扣」。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core.errors import ApiError, bad_request


def allocate_amount(amount: Decimal, weights: dict[str, Decimal], decimals: int) -> dict[str, Decimal]:
    """按权重把 amount 分摊到各键，尾差并入权重最大的一键，保证分摊之和严格等于 amount。"""
    total = sum(weights.values(), m.ZERO)
    if not weights or total <= 0:
        raise bad_request("INVALID_REQUEST", "没有可分摊的金额基数")
    out = {key: m.quantize(amount * weight / total, decimals) for key, weight in weights.items()}
    anchor = max(weights, key=lambda key: (weights[key], key))
    out[anchor] += amount - sum(out.values(), m.ZERO)
    return out


@dataclass(frozen=True)
class CouponSpec:
    """一张券在结算币种下的面额与出资比例。"""

    coupon_id: str
    campaign_id: str | None
    discount: Decimal
    platform_ratio: Decimal
    agent_ratio: Decimal
    merchant_ratio: Decimal
    allowed_categories: tuple[str, ...] | None


@dataclass(frozen=True)
class CouponAllocation:
    """一张券落到订单各行之后的完整拆分。"""

    coupon_id: str
    campaign_id: str | None
    discount: Decimal
    merchant_share: Decimal
    platform_share: Decimal
    agent_share: Decimal
    lines: dict[str, tuple[Decimal, Decimal, Decimal]]     # line_id → (商家自担, 平台补贴, 代理补贴)

    def to_json(self) -> dict:
        return {
            "coupon_id": self.coupon_id, "campaign_id": self.campaign_id, "discount": str(self.discount),
            "merchant_share": str(self.merchant_share), "platform_share": str(self.platform_share),
            "agent_share": str(self.agent_share),
            "lines": {line_id: [str(part) for part in parts] for line_id, parts in self.lines.items()},
        }

    @classmethod
    def from_json(cls, data: dict) -> "CouponAllocation":
        return cls(
            coupon_id=data["coupon_id"], campaign_id=data.get("campaign_id"), discount=Decimal(data["discount"]),
            merchant_share=Decimal(data["merchant_share"]), platform_share=Decimal(data["platform_share"]),
            agent_share=Decimal(data["agent_share"]),
            lines={line_id: tuple(Decimal(part) for part in parts) for line_id, parts in data["lines"].items()},
        )


def split_coupon(
    spec: CouponSpec, gross_by_line: dict[str, Decimal], category_by_line: dict[str, str | None], decimals: int,
) -> CouponAllocation:
    """把一张券摊到订单的商品行上。allowed_categories 为空表示全部正金额行都可分摊。"""
    discount = m.quantize(spec.discount, decimals)          # 券面额先落到币种精度，再谈分摊闭合
    if discount <= 0:
        raise bad_request("INVALID_AMOUNT", f"券 {spec.coupon_id} 的 discount_amount 必须大于 0")
    if spec.platform_ratio + spec.agent_ratio + spec.merchant_ratio != m.ONE:
        raise bad_request("INVALID_REQUEST", f"券 {spec.coupon_id} 的三方出资比例之和必须等于 1")
    eligible = {
        line_id: gross for line_id, gross in gross_by_line.items()
        if gross > 0 and (spec.allowed_categories is None or category_by_line.get(line_id) in spec.allowed_categories)
    }
    if not eligible:
        raise ApiError(409, "COUPON_NOT_APPLICABLE", f"券 {spec.coupon_id} 没有可分摊的商品行")
    # 折扣只摊在可分摊的行上：必须不超过这些行的金额之和，否则某一行会被摊到超过原价、税基变负
    if discount > sum(eligible.values(), m.ZERO):
        raise ApiError(409, "COUPON_EXCEEDS_ORDER", f"券 {spec.coupon_id} 的折扣超过可分摊商品行的金额")

    per_line = allocate_amount(discount, eligible, decimals)

    # 三方份额按“累计比例”取整（商家 → 代理 → 平台）：任何一方都不会因为两方同时进位而变成负数，
    # 且三者之和严格等于券面折扣。
    cumulative_ratio = spec.merchant_ratio + spec.agent_ratio
    merchant_total = m.quantize(discount * spec.merchant_ratio, decimals)
    merchant_agent_total = m.quantize(discount * cumulative_ratio, decimals)
    totals = (merchant_total, merchant_agent_total - merchant_total, discount - merchant_agent_total)

    # 各方在行上同样按累计额取整：每一方逐行相加严格等于自己的份额，且每行每方都不为负
    lines: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    running = m.ZERO
    previous = [m.ZERO, m.ZERO, m.ZERO]
    for line_id, allocated in per_line.items():
        running += allocated
        current = [m.quantize(running * total / discount, decimals) for total in totals]
        lines[line_id] = (current[0] - previous[0], current[2] - previous[2], current[1] - previous[1])
        previous = current
    return CouponAllocation(
        coupon_id=spec.coupon_id, campaign_id=spec.campaign_id, discount=discount,
        merchant_share=totals[0], platform_share=totals[2], agent_share=totals[1], lines=lines,
    )
