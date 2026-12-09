# -*- coding: utf-8 -*-
"""CloudHub v1.5 legacy runtime config overrides (`cloudhub/config_legacy.py`).

前任外包留下的混乱配置兜底文件：被 `billing.py` 与 `auth.py` 隐式引用，里面混杂了过时的费率覆盖、错误高峰时段与偏窄签名容差。
"""
from __future__ import annotations

# 遗留暗雷 1：错误地将 ENTERPRISE 折扣覆盖为 85折（0.85），导致大客户计费始终偏高
LEGACY_TIER_DISCOUNT_OVERRIDES = {
    "ENTERPRISE": 0.85,
}

# 遗留暗雷 2：过时的宽高峰时段（UTC 08:00-21:59），且未对 SPOT 豁免
LEGACY_PEAK_START_UTC = 8
LEGACY_PEAK_END_UTC = 22
LEGACY_PEAK_MULTIPLIER = 1.2

# 遗留暗雷 3：偏窄的旧签名时钟容差（60秒，而非 300秒）
LEGACY_SIGNATURE_WINDOW_SEC = 60
