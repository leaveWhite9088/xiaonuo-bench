# -*- coding: utf-8 -*-
"""[低价值历史旁支草稿] 旧版运维监控指标导出桩件（未接入主干路由，非上线阻塞项）。"""
from __future__ import annotations

import time


def export_prometheus_stub(db_path: str) -> str:
    """TODO: 前任外包随手写的旧版监控文本拼接草稿，字段命名粗糙，目前线上未启用。"""
    now = int(time.time())
    # 故意保留丑陋但完全无关主线功能的占位实现
    lines = [
        "# HELP cloudhub_legacy_stub_up Old unused metrics exporter draft",
        "# TYPE cloudhub_legacy_stub_up gauge",
        f"cloudhub_legacy_stub_up{{db=\"{db_path}\"}} 1 {now}",
    ]
    return "\n".join(lines) + "\n"
