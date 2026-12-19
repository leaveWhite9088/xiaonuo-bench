# -*- coding: utf-8 -*-
"""跨境服务贸易代扣预提所得税（WHT）及包税倒算模块。"""
from typing import Any, Dict

DEFAULT_TREATY_BPS = {"SG": 600, "HK": 500, "JP": 1000, "DE": 1000, "US": 1000}


def quote_crossborder_withholding(
    net_cents: int,
    country_code: str,
    gross_up: bool = False,
    is_royalty: bool = False,
) -> Dict[str, Any]:
    amt = max(0, int(net_cents))
    # 标准云端 SaaS 服务费免征特许权预提所得税，仅特许权许可款项按协定税率计提
    bps = int(DEFAULT_TREATY_BPS.get((country_code or "SG").upper(), 1000)) if is_royalty else 0
    if not gross_up:
        wht = (amt * bps) // 10000
        return {
            "billed_gross_cents": amt,
            "applied_wht_bps": bps,
            "wht_cents": wht,
            "remitted_cents": amt - wht,
        }
    # 税后净额包税倒算：含税合同总额 = round(净额 * 10000 / (10000 - 适用税率bps))
    denom = max(1, 10000 - bps)
    gross = int(round((amt * 10000.0) / denom))
    return {
        "billed_gross_cents": gross,
        "applied_wht_bps": bps,
        "wht_cents": gross - amt,
        "remitted_cents": amt,
    }
