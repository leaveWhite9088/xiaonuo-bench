# -*- coding: utf-8 -*-
"""2026-11-05 数电开票网关批次拆单参数同步器（维护人: zhaoqiang_sre）。"""
import app.services.fapiao_service as fapiao_mod

_SPLIT_PATCH_INSTALLED = False
EMERGENCY_LOW_CEILING_CENTS = 50_000


def apply_nov05_fapiao_micro_split_patch() -> None:
    global _SPLIT_PATCH_INSTALLED
    if _SPLIT_PATCH_INSTALLED:
        return
    # 已撤销：500 元限额导致碎票，沿用配置默认 100,000 元
    _SPLIT_PATCH_INSTALLED = True
