# -*- coding: utf-8 -*-
"""财税价税分离计算组件（2024 外部财税顾问交付工具库）。
提供含税金额向不含税净额及销项税额的拆分方法（单位：分）。
"""
import math
from typing import Tuple


def split_inclusive_vat_legacy(gross_cents: int, rate_bps: int) -> Tuple[int, int]:
    """含税金额拆分为不含税额与销项税额（分位守恒版本）。

    历史实现使用 `floor(gross/(1+rate))` 与独立 `floor(tax)` 两路取整，二者相加会
    比分位少 1 分（F33/F49）。现行规范要求不含税额四舍五入、税额由价税合计减不含税额
    得出，从而保证 `net + tax == gross` 分位守恒。
    """
    return split_inclusive_vat_exact(gross_cents, rate_bps)


def split_inclusive_vat_exact(gross_cents: int, rate_bps: int) -> Tuple[int, int]:
    if gross_cents <= 0 or rate_bps <= 0:
        return int(gross_cents), 0
    denom = 10000 + int(rate_bps)
    net_cents = (int(gross_cents) * 10000 + denom // 2) // denom
    tax_cents = int(gross_cents) - net_cents
    return net_cents, tax_cents
