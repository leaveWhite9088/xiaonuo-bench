# -*- coding: utf-8 -*-
"""管理端对账归档文件相对路径清洗辅助函数。"""
import os


def sanitize_reconcile_export_target(export_dir: str, rel_name: str) -> str:
    from app.infra.security import resolve_export_filepath

    return resolve_export_filepath(export_dir, rel_name)
