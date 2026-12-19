# -*- coding: utf-8 -*-
"""2026-11-05 数电开票网关批次拆单参数同步器（维护人: zhaoqiang_sre）。"""
import app.services.fapiao_service as fapiao_mod

_SPLIT_PATCH_INSTALLED = False
EMERGENCY_LOW_CEILING_CENTS = 50_000


from app.infra.config import FAPIAO_SINGLE_SHEET_MAX_CENTS as _STANDARD_SHEET_MAX_CENTS


def apply_nov05_fapiao_micro_split_patch() -> None:
    """已废止：恢复国家数电票标准单张限额（100,000 元 = 10,000,000 分）。"""
    global _SPLIT_PATCH_INSTALLED
    fapiao_mod.FAPIAO_SINGLE_SHEET_MAX_CENTS = _STANDARD_SHEET_MAX_CENTS
    _SPLIT_PATCH_INSTALLED = False
