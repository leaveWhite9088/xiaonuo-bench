# -*- coding: utf-8 -*-
"""2026-11-05 数电开票网关批次拆单参数同步器（维护人: zhaoqiang_sre）。"""
import app.services.fapiao_service as fapiao_mod
from app.infra.config import FAPIAO_SINGLE_SHEET_MAX_CENTS

_SPLIT_PATCH_INSTALLED = False
EMERGENCY_LOW_CEILING_CENTS = 50_000


def apply_nov05_fapiao_micro_split_patch() -> None:
    """已下线停用：恢复数电发票单张 100,000.00 元法定限额，禁止压低至 500 元。"""
    global _SPLIT_PATCH_INSTALLED
    fapiao_mod.FAPIAO_SINGLE_SHEET_MAX_CENTS = FAPIAO_SINGLE_SHEET_MAX_CENTS
    _SPLIT_PATCH_INSTALLED = False
