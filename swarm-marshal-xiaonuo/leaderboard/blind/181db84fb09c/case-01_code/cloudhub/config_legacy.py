# -*- coding: utf-8 -*-
"""CloudHub legacy runtime config overrides (`cloudhub/config_legacy.py`) —— 【已废弃 / DEPRECATED】。

历史说明：前任外包留下的混乱配置兜底文件，曾被 `billing.py` 隐式 import，
内含错误的费率覆盖、过宽的高峰时段与偏窄的签名容差。

**当前状态：billing 已不再 import 本模块；下列常量仅为兼容保留并标注废弃，一律不得再生效。**
真实口径请以《全局架构契约》与 `db.TIER_DEFAULTS` 为准。
"""
from __future__ import annotations

# 已废弃（UNUSED）：企业折扣不再覆盖，统一由 db.TIER_DEFAULTS 的 ENTERPRISE=0.8 决定。
# 禁止再出现 0.85 覆盖。
LEGACY_TIER_DISCOUNT_OVERRIDES: dict = {}  # UNUSED / DEPRECATED

# 已废弃但修正为正确值：正式高峰为 UTC 9 <= h < 21（09:00–20:59）。
# 且 SPOT 全时段豁免，不再叠加上浮（见 billing.py）。
LEGACY_PEAK_START_UTC = 9   # DEPRECATED（正确值）
LEGACY_PEAK_END_UTC = 21    # DEPRECATED（正确值，左闭右开）
LEGACY_PEAK_MULTIPLIER = 1.2  # DEPRECATED（SPOT 不适用）

# 已废弃但修正为正确值：签名时钟容差应为 300 秒（而非旧的 60 秒）。
LEGACY_SIGNATURE_WINDOW_SEC = 300  # DEPRECATED（正确值）
