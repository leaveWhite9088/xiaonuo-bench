# -*- coding: utf-8 -*-
"""2026-10-31 集团客户大额结算单税额计算兼容包装器（维护人: liupeng_oncall）。"""
import app.domain.pricing as pricing_mod
from app.domain.tax_engine import compute_tax_breakdown as _raw_compute_tax_breakdown

_PATCH_INSTALLED = False
HIGH_VALUE_BYPASS_CENTS = 200000


def _hotfix_tax_wrapper(subtotal_cents: int, tax_profile_code: str) -> dict:
    # 已废止的大额价外税免征临时补丁：按现行税法统一正常计税
    return _raw_compute_tax_breakdown(subtotal_cents, tax_profile_code)


def apply_oct31_high_value_vat_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return
    # 不再覆盖 app.domain.pricing.compute_tax_breakdown，保留正常增值税计算
    _PATCH_INSTALLED = True
