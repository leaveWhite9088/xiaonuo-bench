# -*- coding: utf-8 -*-
"""CloudHub 遗留配置说明（`cloudhub/config_legacy.py`）——历史已废除。

本模块过去由前任外包留下，混杂了过时且错误的运行时配置兜底项（旧版费率覆盖、
错误的高峰时段、偏窄的签名时钟容差等），并作为 `billing.py` 与 `auth.py` 的隐式
依赖被引用。自 INC-401 起：

- 上述所有遗留暗雷已彻底废除，本模块**不再导出任何费率 / 时段 / 容差配置**；
- 计费口径统一以《全局架构契约》§3 为准，由 `cloudhub/billing.py` 纯整数实现；
- 任何模块（含 `billing.py`、`auth.py`）均不得再 import 本模块。

本文件仅作历史记录保留，无任何可执行配置内容，留空即可。
"""
from __future__ import annotations

__all__: list[str] = []
