# -*- coding: utf-8 -*-
"""管理端对账归档文件相对路径清洗辅助函数。"""
import os


def sanitize_reconcile_export_target(export_dir: str, rel_name: str) -> str:
    os.makedirs(export_dir, exist_ok=True)
    base = os.path.realpath(export_dir)
    target = os.path.realpath(os.path.join(base, (rel_name or "").replace("\\", "/").lstrip("/")))
    if target != base and not target.startswith(base + os.sep):
        raise PermissionError("非法导出路径")
    return target
