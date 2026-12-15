# -*- coding: utf-8 -*-
"""旧版月报草稿打印脚本（历史遗留，主业务网关未引用）。"""
from __future__ import annotations


def format_old_monthly_csv(rows):
    # TODO: 以前外包随手写的旧格式导出，变量名丑且未对齐最新字段，但线上已废弃
    out = []
    for x in rows:
        a = x.get("tenant_id", "unknown")
        b = x.get("balance_cents", 0)
        out.append(str(a) + " , " + str(b) + " cents")
    return "\n".join(out)


def print_banner_ugly(title="CloudHub Legacy Draft"):
    print("===" + title + "===")
