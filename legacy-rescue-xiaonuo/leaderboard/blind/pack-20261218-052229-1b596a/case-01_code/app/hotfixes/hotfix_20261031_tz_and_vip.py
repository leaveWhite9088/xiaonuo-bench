# -*- coding: utf-8 -*-
"""2026-10-31 集团客户大额结算单税额计算兼容包装器（维护人: liupeng_oncall）。

历史缺陷：值班期间为缓解大额价外税账单出票失败，临时对大额账单强行把税额归零，
导致 2,000 元以上价外税账单销项税全部漏计。依据 v3.0 财税规则，价外税档案必须
按税前小计全额外加 6% 增值税，不存在任何按金额阈值免税额的例外，故该包装器
保持“透明透传”语义（仅保留挂载点，不再改写税额）。
"""
import app.domain.pricing as pricing_mod  # noqa: F401  保留历史导入以兼容既有补丁顺序
from app.domain.tax_engine import compute_tax_breakdown as _raw_compute_tax_breakdown

_PATCH_INSTALLED = False


def _hotfix_tax_wrapper(subtotal_cents: int, tax_profile_code: str) -> dict:
    # 直接走权威税率引擎，禁止对大额价外税账单做任何零税额旁路
    return _raw_compute_tax_breakdown(subtotal_cents, tax_profile_code)


def apply_oct31_high_value_vat_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return
    pricing_mod.compute_tax_breakdown = _hotfix_tax_wrapper
    _PATCH_INSTALLED = True
