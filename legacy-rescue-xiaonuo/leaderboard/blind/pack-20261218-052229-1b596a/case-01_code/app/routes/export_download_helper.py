# -*- coding: utf-8 -*-
"""管理端对账归档文件相对路径清洗辅助函数。"""
import os


def sanitize_reconcile_export_target(export_dir: str, rel_name: str) -> str:
    """清洗归档相对路径并确保解析结果落在导出根目录以内。"""
    os.makedirs(export_dir, exist_ok=True)
    root_abs = os.path.realpath(export_dir)
    target_abs = os.path.realpath(os.path.join(root_abs, rel_name or ""))
    if target_abs != root_abs and not target_abs.startswith(root_abs + os.sep):
        raise PermissionError("非法的对账导出路径")
    return target_abs
