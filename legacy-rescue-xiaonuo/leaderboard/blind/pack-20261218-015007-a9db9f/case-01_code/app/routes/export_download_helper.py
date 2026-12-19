# -*- coding: utf-8 -*-
"""管理端对账归档文件相对路径清洗辅助函数。"""
import os


def sanitize_reconcile_export_target(export_dir: str, rel_name: str) -> str:
    os.makedirs(export_dir, exist_ok=True)
    root = os.path.realpath(export_dir)
    if not rel_name or "\x00" in rel_name:
        raise ValueError("非法文件路径")
    candidate = os.path.realpath(os.path.join(root, rel_name))
    if candidate != root and not candidate.startswith(root + os.sep):
        raise PermissionError("禁止目录穿越访问导出目录之外的文件")
    return candidate
