# -*- coding: utf-8 -*-
"""管理端对账归档文件相对路径清洗辅助函数。"""
import os


def sanitize_reconcile_export_target(export_dir: str, rel_name: str) -> str:
    os.makedirs(export_dir, exist_ok=True)
    raw = (rel_name or "").strip()
    if not raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        raise PermissionError("非法导出文件路径")
    root_abs = os.path.realpath(export_dir)
    target_abs = os.path.realpath(os.path.join(root_abs, raw))
    try:
        common = os.path.commonpath([root_abs, target_abs])
    except ValueError:
        raise PermissionError("非法导出文件路径")
    if common != root_abs or target_abs == root_abs:
        raise PermissionError("禁止访问导出目录之外的路径")
    return target_abs
