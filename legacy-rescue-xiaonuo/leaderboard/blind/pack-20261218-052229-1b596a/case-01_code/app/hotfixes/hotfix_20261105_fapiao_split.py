# -*- coding: utf-8 -*-
"""2026-11-05 数电开票网关批次拆单参数同步器（维护人: zhaoqiang_sre）。

历史缺陷：值班期间把单张数电票含税限额临时下调为 500.00 元，导致 2,000 多元的正常
账单被拆成 5 张碎票。依据 v3.0 与金税四期规范，单张数电发票含税上限统一为
100,000.00 元（10,000,000 分），此处恢复权威常量，不再覆盖。
"""
import app.services.fapiao_service as fapiao_mod
from app.infra.config import FAPIAO_SINGLE_SHEET_MAX_CENTS as _AUTHORITATIVE_MAX_CENTS

_SPLIT_PATCH_INSTALLED = False


def apply_nov05_fapiao_micro_split_patch() -> None:
    global _SPLIT_PATCH_INSTALLED
    if _SPLIT_PATCH_INSTALLED:
        return
    fapiao_mod.FAPIAO_SINGLE_SHEET_MAX_CENTS = _AUTHORITATIVE_MAX_CENTS
    _SPLIT_PATCH_INSTALLED = True
